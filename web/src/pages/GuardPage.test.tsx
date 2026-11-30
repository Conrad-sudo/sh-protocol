import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { decodeFunctionData, encodeFunctionData, encodeFunctionResult, toHex, type Hex } from 'viem'
import { resetClientForTests } from '../api/client'
import { GUARD_ABI, WALLET_ABI } from '../lib/guardAbi'
import { routes } from '../routes'
import { SEPOLIA } from '../test/fixtures'
import { answerRpc, isRpc, json, makeWagmiConfig, renderRoutes, setViewportWidth } from '../test/utils'

const NOW = Math.floor(Date.now() / 1000)
const ACCOUNT = '0x2222222222222222222222222222222222222222'
const OWNER = '0x1111111111111111111111111111111111111111'
const GUARD = '0x9999999999999999999999999999999999999999'
const GUARDIAN = '0x4444444444444444444444444444444444444444'
const ENTRY_ID = `0x${'e1'.repeat(32)}` as Hex
const TX_HASH = `0x${'78'.repeat(32)}`
const ABI = [...GUARD_ABI, ...WALLET_ABI]

interface Chain {
  /** The wallet's guard, or null for a wallet from before theft protection. */
  guard?: string | null
  frozen?: boolean
  /** When the linked change can run; null when nothing waits under the link. */
  readyAt?: number | null
}

/**
 * Mitfah's server is down (every /api call fails); the chain answers the page's reads, and the
 * guardian's wallet sends.
 */
function stubChain({ guard = GUARD, frozen = false, readyAt = NOW + 3_600 }: Chain = {}) {
  const sent: Record<string, string>[] = []
  const simulated: Record<string, string>[] = []
  vi.stubGlobal(
    'fetch',
    vi.fn((url: string, init?: RequestInit) => {
      if (!isRpc(url)) return Promise.resolve(json(502, { detail: 'Bad gateway' }))
      return Promise.resolve(
        answerRpc(init, {
          eth_call: ([call]) => {
            const { to, data, from } = call as { to: string; data: Hex; from?: string }
            const { functionName } = decodeFunctionData({ abi: ABI, data })
            if (from) simulated.push({ to, data, from })
            switch (functionName) {
              case 'owner':
                return encodeFunctionResult({ abi: WALLET_ABI, functionName: 'owner', result: OWNER })
              case 'OWNER_GUARD':
                if (!guard) throw new Error('no such function')
                return encodeFunctionResult({ abi: WALLET_ABI, functionName: 'OWNER_GUARD', result: guard as Hex })
              case 'protectionOf':
                return encodeFunctionResult({
                  abi: GUARD_ABI,
                  functionName: 'protectionOf',
                  result: { guardian: GUARDIAN, waitSeconds: 172_800, noWaitBps: 100, frozen, epoch: 0 },
                })
              case 'turnOffAt':
                return encodeFunctionResult({ abi: GUARD_ABI, functionName: 'turnOffAt', result: 0 })
              case 'entryOf':
                return encodeFunctionResult({
                  abi: GUARD_ABI,
                  functionName: 'entryOf',
                  result: readyAt === null ? { account: `0x${'00'.repeat(20)}`, readyAt: 0 } : { account: ACCOUNT, readyAt },
                })
              default:
                return '0x'
            }
          },
          eth_getBlockByNumber: () => ({ number: '0x10', hash: `0x${'bb'.repeat(32)}`, timestamp: toHex(NOW), transactions: [] }),
          eth_blockNumber: () => '0x11',
          eth_sendTransaction: ([tx]) => {
            sent.push(tx as Record<string, string>)
            return TX_HASH
          },
          eth_getTransactionReceipt: () => ({
            transactionHash: TX_HASH,
            transactionIndex: '0x0',
            blockHash: `0x${'bb'.repeat(32)}`,
            blockNumber: '0x11',
            from: GUARDIAN,
            to: GUARD,
            cumulativeGasUsed: '0x5208',
            gasUsed: '0x5208',
            effectiveGasPrice: '0x1',
            contractAddress: null,
            logs: [],
            logsBloom: `0x${'00'.repeat(256)}`,
            status: '0x1',
            type: '0x2',
          }),
        }),
      )
    }),
  )
  return { sent, simulated }
}

const link = (query: string) => `/guard?chain=${SEPOLIA}&wallet=${ACCOUNT}&${query}`

describe('the /guard page', () => {
  beforeEach(() => {
    resetClientForTests()
    localStorage.clear()
    sessionStorage.clear()
    setViewportWidth(1280)
  })

  afterEach(() => {
    cleanup()
    vi.unstubAllGlobals()
    vi.restoreAllMocks()
  })

  it("reads the waiting change from the chain while Mitfah is down, and the guardian cancels it from its own wallet", async () => {
    const chain = stubChain()
    const user = userEvent.setup()
    await renderRoutes(routes, link(`entry=${ENTRY_ID}`), { wagmiConfig: makeWagmiConfig(undefined, GUARDIAN) })

    expect(await screen.findByRole('heading', { name: 'Cancel a waiting change', level: 1 })).toBeInTheDocument()
    expect(await screen.findByText(/^Can run from .* \(in 1 h\)$/)).toBeInTheDocument()
    const cancel = screen.getByRole('button', { name: 'Cancel it' })
    // Not until the guardian's wallet is connected.
    expect(cancel).toBeDisabled()
    await user.click(screen.getByRole('button', { name: 'Connect a wallet' }))
    await user.click(await screen.findByRole('button', { name: 'Mock Connector' }))
    await waitFor(() => expect(cancel).toBeEnabled())
    await user.click(cancel)

    expect(await screen.findByText(/^Cancelled\. That change won't run\./)).toBeInTheDocument()
    const data = encodeFunctionData({ abi: GUARD_ABI, functionName: 'cancel', args: [ENTRY_ID] })
    // Tried first as the guardian, then sent from its wallet, which pays.
    expect(chain.simulated).toEqual([{ to: GUARD, data, from: GUARDIAN }])
    expect(chain.sent).toEqual([expect.objectContaining({ from: GUARDIAN, to: GUARD, data })])
  })

  it('says when nothing waits under the link any more', async () => {
    stubChain({ readyAt: null })
    await renderRoutes(routes, link(`entry=${ENTRY_ID}`))
    expect(
      await screen.findByText('Nothing is waiting under this link: it already ran, was cancelled, or the wallet was frozen.'),
    ).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Cancel it' })).toBeNull()
  })

  it('freezes, unless the wallet is frozen already', async () => {
    stubChain({ frozen: true })
    await renderRoutes(routes, link('do=freeze'))
    expect(await screen.findByText('The wallet is frozen already.')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Freeze the wallet' })).toBeNull()
  })

  it('says so for a wallet without theft protection, and for a link that is not whole', async () => {
    stubChain({ guard: null })
    await renderRoutes(routes, link('do=freeze'))
    expect(await screen.findByText('This wallet has no theft protection on, so there is nothing to do here.')).toBeInTheDocument()
    cleanup()
    await renderRoutes(routes, `/guard?chain=${SEPOLIA}&wallet=0x1234`)
    expect(await screen.findByRole('heading', { name: "This link isn't complete" })).toBeInTheDocument()
  })
})

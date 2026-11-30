import { AxeBuilder } from '@axe-core/playwright'
import { expect, test, type Page, type Route } from '@playwright/test'
import { decodeFunctionData, encodeFunctionData, encodeFunctionResult, parseAbi, toHex, type Hex } from 'viem'
import { FAKE_WALLET_NAME, installFakeWallet, type WalletTx } from './fakeWallet.ts'
import {
  agentsListing,
  expectNoSidewaysScroll,
  expectTheme,
  isAgentsPath,
  isApiUrl,
  ME,
  OWNER,
  passkey,
  snap,
  TOKEN,
  walletState,
} from './helpers.ts'

/*
 * Theft protection in a real browser, at every screen size and in both themes: the Controls card
 * with a change the guard held back and what is waiting, and the /guard page an alert links to,
 * which reads the chain itself while Mitfah's server is down.
 */

const SEPOLIA = 11155111
const ADDRESS = '0x2222222222222222222222222222222222222222'
const GUARD = '0x9999999999999999999999999999999999999999'
const GUARDIAN = '0x4444444444444444444444444444444444444444'
const ENTRY_ID = `0x${'e1'.repeat(32)}` as Hex
const TX_HASH = `0x${'78'.repeat(32)}`
const NOW = Math.floor(Date.now() / 1000)

const PROTECTION = { on: true, guardian: GUARDIAN, wait_secs: 172_800, no_wait_bps: 100, frozen: false, epoch: 0 }

/** The ABI the /guard page reads (src/lib/guardAbi.ts, which the e2e build cannot import). */
const ABI = parseAbi([
  'struct Protection { address guardian; uint32 waitSeconds; uint16 noWaitBps; bool frozen; uint40 epoch; }',
  'struct Entry { address account; uint48 readyAt; }',
  'function protectionOf(address account) view returns (Protection)',
  'function entryOf(bytes32 id) view returns (Entry)',
  'function turnOffAt(address account) view returns (uint48)',
  'function cancel(bytes32 id)',
  'function freeze(address account)',
  'function OWNER_GUARD() view returns (address)',
  'function owner() view returns (address)',
])

function entry(id: string, description: string, readyAt: number) {
  return {
    id,
    target: ADDRESS,
    runs_on: 'wallet',
    data: `0x6a7f2a6d${'00'.repeat(31)}32`,
    description,
    queued_tx: TX_HASH,
    queued_at: NOW - 600,
    ready_at: readyAt,
    expires_at: readyAt + 604_800,
    ready: readyAt <= NOW,
    cancel_url: `http://localhost:3000/guard?chain=${SEPOLIA}&wallet=${ADDRESS}&entry=${id}`,
  }
}

const GUARD_STATE = {
  available: true,
  guard: GUARD,
  protection: PROTECTION,
  turn_off_at: 0,
  entries: [
    entry(ENTRY_ID, 'Withdraw 0.5 ETH to 0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC', NOW + 2 * 86_400 - 1_800),
    entry(`0x${'e2'.repeat(32)}`, 'Set the spending limit to $500', NOW - 600),
  ],
  events: [
    {
      event: 'Queued',
      text: 'A change is waiting on your wallet: Set the spending limit to $500. It can run from tomorrow.',
      tx_hash: TX_HASH,
      mined_at: NOW - 600,
      block: 10,
    },
  ],
  limits: { min_wait_secs: 3_600, max_wait_secs: 2_592_000, ready_for_secs: 604_800, turn_off_delay_secs: 2_592_000, bps: 10_000 },
  freeze_url: `http://localhost:3000/guard?chain=${SEPOLIA}&wallet=${ADDRESS}&do=freeze`,
}

const HELD = {
  reason: 'must_wait',
  message:
    "Theft protection is on, so this change waits 2 days before it can run. Queue it now, or run it at once with a passkey's or your guardian's approval.",
  account: ADDRESS,
  guard: GUARD,
  target: ADDRESS,
  data: `0x6a7f2a6d${'00'.repeat(31)}32`,
  entry_id: ENTRY_ID,
  wait_secs: 172_800,
  ready_at: null,
  ready_for_secs: 604_800,
  queue_tx: { to: GUARD, data: `0x5bd1a9c2${'00'.repeat(64)}`, value: '0x0', gas: '0x9c40' },
  protection: PROTECTION,
}

async function scan(page: Page) {
  // Endless animations (spinners) never settle, so only the ones with an end are waited for.
  await page.waitForFunction(() =>
    document
      .getAnimations()
      .every(animation => animation.playState !== 'running' || animation.effect?.getComputedTiming().endTime === Infinity),
  )
  const { violations } = await new AxeBuilder({ page }).withTags(['wcag2a', 'wcag2aa', 'wcag21a', 'wcag21aa']).analyze()
  return violations
    .filter(violation => violation.impact === 'serious' || violation.impact === 'critical')
    .map(violation => `${violation.id} (${violation.impact}): ${violation.nodes.map(node => node.target).join(' · ')}`)
}

test("the Theft protection card: a held change, what is waiting, and a second key's cancel", async ({ page }, testInfo) => {
  // Three full-page screenshots of the longest page: on a phone, each takes seconds.
  test.slow()
  await installFakeWallet(page, {
    address: OWNER,
    chainId: SEPOLIA,
    signMessage: async () => {
      throw new Error('Nothing is signed here.')
    },
    sendTransaction: async () => TX_HASH,
  })
  await page.route(isApiUrl, route => {
    const path = new URL(route.request().url()).pathname
    if (isAgentsPath(path)) return route.fulfill({ json: agentsListing() })
    switch (path) {
      case '/api/auth/refresh':
        return route.fulfill({ json: TOKEN })
      case '/api/me':
        return route.fulfill({ json: { ...ME, owner_addr: OWNER, wallet_chains: [SEPOLIA] } })
      case '/api/chains':
        return route.fulfill({ json: { chains: [{ chain_id: SEPOLIA, name: 'sepolia-fork', native_ticker: 'ETH', fork: true }] } })
      case `/api/wallet/${SEPOLIA}`:
        return route.fulfill({ json: walletState(SEPOLIA, ADDRESS, { protection: PROTECTION }) })
      case `/api/wallet/${SEPOLIA}/guard`:
        return route.fulfill({ json: GUARD_STATE })
      case '/api/passkeys':
        return route.fulfill({ json: { passkeys: [passkey()] } })
      case '/api/wallet/daily-limit/prepare':
        return route.fulfill({ json: { tx: null, guard: HELD } })
      case '/api/wallet/guard/sign/options':
        // No passkey of this account on the wallet: the guardian is the way.
        return route.fulfill({ status: 200, json: { purpose: 'approve', deadline: NOW + 1_800, digest: '0x', typed_data: {}, guardian: GUARDIAN, passkey: null } })
      default:
        return route.fulfill({ status: 404, json: { detail: 'Not Found' } })
    }
  })
  await page.goto('/controls')
  await expectTheme(page, testInfo)

  const card = page.locator('.mf-card').filter({ has: page.getByRole('heading', { name: 'Theft protection', level: 2 }) })
  await expect(card.getByText('Withdraw 0.5 ETH to 0x3C44CdDdB6a900fa2b585dd299e03d12FA4293BC')).toBeVisible()
  await expect(card.getByText(/Can run in 1 d 23 h/)).toBeVisible()
  await expect(card.getByText('Ready', { exact: true })).toBeVisible()
  // The alert's link is left out: the card has the actions.
  await expect(card.getByText(/It can run from tomorrow\.$/)).toBeVisible()
  await expectNoSidewaysScroll(page)
  await card.scrollIntoViewIfNeeded()
  await snap(page, testInfo, 'guard-card')

  await page.locator('.mf-owner-bar').getByRole('button', { name: 'Connect wallet' }).click()
  await page.getByRole('dialog').getByRole('button', { name: FAKE_WALLET_NAME }).click()
  await expect(page.getByText('Owner connected')).toBeVisible()

  const limit = page.getByLabel('Limit per period', { exact: true })
  await limit.fill('50')
  await page.locator('form').filter({ has: limit }).getByRole('button', { name: 'Save' }).click()
  await expect(page.getByText(HELD.message)).toBeVisible()
  await expect(page.getByRole('button', { name: 'Queue it' })).toBeVisible()
  await expect(page.getByRole('button', { name: 'Approve with your guardian' })).toBeVisible()
  await expectNoSidewaysScroll(page)
  await snap(page, testInfo, 'guard-held')
  expect(await scan(page)).toEqual([])

  await card.getByRole('button', { name: 'Cancel' }).first().click()
  const dialog = page.getByRole('dialog', { name: 'Cancel this change?' })
  await expect(dialog.getByRole('button', { name: 'Cancel with a passkey' })).toBeVisible()
  await expect(dialog.getByRole('button', { name: 'Copy a link for your guardian' })).toBeVisible()
  await expectNoSidewaysScroll(page)
  await snap(page, testInfo, 'guard-cancel-dialog')
  expect(await scan(page)).toEqual([])
})

/** Answers a node's JSON-RPC for the /guard page, from Node: a wallet with a change waiting. */
function answerChain(route: Route, sent: WalletTx[]) {
  const request = route.request()
  const cors = { 'Access-Control-Allow-Origin': '*', 'Access-Control-Allow-Headers': '*', 'Access-Control-Allow-Methods': 'POST' }
  if (request.method() === 'OPTIONS') return route.fulfill({ status: 204, headers: cors })
  const body = request.postDataJSON() as { id: number; method: string; params: unknown[] } | { id: number; method: string; params: unknown[] }[]
  const answer = ({ id, method, params }: { id: number; method: string; params: unknown[] }) => ({
    jsonrpc: '2.0',
    id,
    result: node(method, params, sent),
  })
  return route.fulfill({ headers: cors, json: Array.isArray(body) ? body.map(answer) : answer(body) })
}

function node(method: string, params: unknown[], sent: WalletTx[]): unknown {
  switch (method) {
    case 'eth_chainId':
      return toHex(SEPOLIA)
    case 'eth_blockNumber':
      return '0x11'
    case 'eth_getBlockByNumber':
      return { number: '0x11', hash: `0x${'bb'.repeat(32)}`, timestamp: toHex(NOW), transactions: [] }
    case 'eth_getTransactionReceipt':
      return sent.length === 0
        ? null
        : {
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
          }
    case 'eth_call': {
      const { data } = params[0] as { data: Hex }
      const { functionName } = decodeFunctionData({ abi: ABI, data })
      if (functionName === 'owner') return encodeFunctionResult({ abi: ABI, functionName, result: OWNER })
      if (functionName === 'OWNER_GUARD') return encodeFunctionResult({ abi: ABI, functionName, result: GUARD })
      if (functionName === 'protectionOf') {
        return encodeFunctionResult({
          abi: ABI,
          functionName,
          result: { guardian: GUARDIAN, waitSeconds: 172_800, noWaitBps: 100, frozen: false, epoch: 0 },
        })
      }
      if (functionName === 'turnOffAt') return encodeFunctionResult({ abi: ABI, functionName, result: 0 })
      if (functionName === 'entryOf') {
        return encodeFunctionResult({ abi: ABI, functionName, result: { account: ADDRESS, readyAt: NOW + 3_600 } })
      }
      return '0x'
    }
    default:
      throw new Error(`No test answer for ${method}`)
  }
}

test("the /guard page: read from the chain while Mitfah is down, and the guardian's own cancel", async ({ page }, testInfo) => {
  const sent: WalletTx[] = []
  await installFakeWallet(page, {
    address: GUARDIAN,
    chainId: SEPOLIA,
    signMessage: async () => {
      throw new Error('Nothing is signed here.')
    },
    sendTransaction: async tx => {
      sent.push(tx)
      return TX_HASH
    },
    // A real wallet sends its reads to its own node: the same answers here.
    request: async (method, params) => node(method, params, sent),
  })
  // Mitfah's server is down.
  await page.route(isApiUrl, route => route.fulfill({ status: 502, body: 'Bad gateway' }))
  // The network's public node, as viem reaches it.
  await page.route(url => url.hostname !== 'localhost', route => answerChain(route, sent))

  await page.goto(`/guard?chain=${SEPOLIA}&wallet=${ADDRESS}&entry=${ENTRY_ID}`)
  await expectTheme(page, testInfo)
  await expect(page.getByRole('heading', { name: 'Cancel a waiting change', level: 1 })).toBeVisible()
  await expect(page.getByText(/^Can run from .* \(in (59 min|1 h)\)$/)).toBeVisible()
  await expectNoSidewaysScroll(page)
  await snap(page, testInfo, 'guard-page')
  expect(await scan(page)).toEqual([])

  await page.getByRole('button', { name: 'Connect a wallet' }).click()
  await page.getByRole('dialog').getByRole('button', { name: FAKE_WALLET_NAME }).click()
  await page.getByRole('button', { name: 'Cancel it' }).click()
  await expect(page.getByText(/^Cancelled\. That change won't run\./)).toBeVisible()
  expect(sent).toEqual([
    expect.objectContaining({
      to: GUARD,
      data: encodeFunctionData({ abi: ABI, functionName: 'cancel', args: [ENTRY_ID] }),
    }),
  ])
  await snap(page, testInfo, 'guard-page-done')
})

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen, waitFor, within } from '@testing-library/react'
import userEvent, { type UserEvent } from '@testing-library/user-event'
import { encodeFunctionData, hashTypedData, hexToBytes, keccak256, type Hex } from 'viem'
import { resetClientForTests } from '../../api/client'
import type { GuardBlock, GuardEntry, GuardState, GuardTypedData, Protection, SignOptions } from '../../api/types'
import { typedDataDefinition } from '../../lib/guard'
import { GUARD_ABI } from '../../lib/guardAbi'
import { toBase64Url } from '../../lib/passkey'
import { routes } from '../../routes'
import { makePasskey, makeWalletState, PASSKEY_CREDENTIAL, SEPOLIA } from '../../test/fixtures'
import { answerRpc, isRpc, json, makeWagmiConfig, ME, renderRoutes, setViewportWidth, TOKEN, WALLET } from '../../test/utils'
import { installPasskeys, signedCredential } from '../../test/webauthn'

// Polling waits 2 s between checks; the tests don't.
vi.mock('../../lib/tx', async importOriginal => ({
  ...(await importOriginal<typeof import('../../lib/tx')>()),
  sleep: () => Promise.resolve(),
}))

const NOW = Math.floor(Date.now() / 1000)
const ACCOUNT = '0x2222222222222222222222222222222222222222'
const GUARD = '0x9999999999999999999999999999999999999999'
const GUARDIAN = '0x4444444444444444444444444444444444444444'
/** Where a recovery hands the wallet: an address the user holds apart from the old owner key. */
const NEW_OWNER = '0x5555555555555555555555555555555555555555'
const CONSENT_SIGNATURE = `0x${'c5'.repeat(65)}`
const TX_HASH = `0x${'78'.repeat(32)}`
/** The limit change the guard holds back, as the owner's wallet would send it. */
const LIMIT_DATA = `0x6a7f2a6d${'00'.repeat(31)}32`
const ENTRY_ID = `0x${'e1'.repeat(32)}`
const QUEUE_TX = { to: GUARD, data: `0x5bd1a9c2${'00'.repeat(64)}`, value: '0x0', gas: '0x9c40' }

const PROTECTION: Protection = {
  on: true,
  guardian: GUARDIAN,
  wait_secs: 172_800,
  no_wait_bps: 100,
  frozen: false,
  epoch: 0,
}

/** POST /api/wallet/daily-limit/prepare's answer when the guard holds the change back. */
const HELD: GuardBlock = {
  reason: 'must_wait',
  message:
    "Theft protection is on, so this change waits 2 days before it can run. Queue it now, or run it at once with a passkey's or your guardian's approval.",
  account: ACCOUNT,
  guard: GUARD,
  target: ACCOUNT,
  data: LIMIT_DATA,
  entry_id: ENTRY_ID,
  wait_secs: 172_800,
  ready_at: null,
  ready_for_secs: 604_800,
  queue_tx: QUEUE_TX,
  protection: PROTECTION,
}

function entry(overrides: Partial<GuardEntry> = {}): GuardEntry {
  const readyAt = overrides.ready_at ?? NOW + 2 * 86_400 - 1_800
  return {
    id: ENTRY_ID,
    target: ACCOUNT,
    runs_on: 'wallet',
    data: LIMIT_DATA,
    description: 'Set the spending limit to $50',
    queued_tx: TX_HASH,
    queued_at: NOW - 1_800,
    ready_at: readyAt,
    expires_at: readyAt + 604_800,
    ready: false,
    cancel_url: `https://mitfah.com/guard?chain=${SEPOLIA}&wallet=${ACCOUNT}&entry=${ENTRY_ID}`,
    ...overrides,
  }
}

function guardState(entries: GuardEntry[] = [], protection: Protection = PROTECTION): GuardState {
  return {
    available: true,
    guard: GUARD,
    protection,
    turn_off_at: 0,
    entries,
    events: [],
    limits: { min_wait_secs: 3_600, max_wait_secs: 2_592_000, ready_for_secs: 604_800, turn_off_delay_secs: 2_592_000, bps: 10_000 },
    freeze_url: `https://mitfah.com/guard?chain=${SEPOLIA}&wallet=${ACCOUNT}&do=freeze`,
  }
}

const DOMAIN_TYPE = [
  { name: 'name', type: 'string' },
  { name: 'version', type: 'string' },
  { name: 'chainId', type: 'uint256' },
  { name: 'verifyingContract', type: 'address' },
]
const TYPES = {
  Approve: [
    { name: 'account', type: 'address' },
    { name: 'target', type: 'address' },
    { name: 'dataHash', type: 'bytes32' },
    { name: 'deadline', type: 'uint48' },
  ],
  Cancel: [
    { name: 'id', type: 'bytes32' },
    { name: 'readyAt', type: 'uint48' },
    { name: 'deadline', type: 'uint48' },
  ],
  Recover: [
    { name: 'account', type: 'address' },
    { name: 'newOwner', type: 'address' },
    { name: 'epoch', type: 'uint40' },
    { name: 'deadline', type: 'uint48' },
  ],
}

/** POST /api/wallet/guard/sign/options as the server works it out; `tamper` changes the message after. */
function signOptions(body: Record<string, unknown>, readyAt: number, tamper?: (message: GuardTypedData['message']) => void) {
  const deadline = NOW + 1_800
  const primaryType = body.purpose === 'approve' ? 'Approve' : body.purpose === 'recover' ? 'Recover' : 'Cancel'
  const message: GuardTypedData['message'] =
    primaryType === 'Approve'
      ? { account: ACCOUNT, target: String(body.target), dataHash: keccak256(body.data as Hex), deadline }
      : primaryType === 'Recover'
        ? { account: ACCOUNT, newOwner: String(body.new_owner), epoch: 0, deadline }
        : { id: String(body.entry_id), readyAt, deadline }
  const typed: GuardTypedData = {
    types: { EIP712Domain: DOMAIN_TYPE, [primaryType]: TYPES[primaryType] },
    primaryType,
    domain: { name: 'OwnerGuard', version: '1', chainId: SEPOLIA, verifyingContract: GUARD },
    message,
  }
  const digest = hashTypedData(typedDataDefinition(typed))
  tamper?.(message)
  const options: SignOptions = {
    purpose: body.purpose as SignOptions['purpose'],
    deadline,
    digest,
    typed_data: typed,
    guardian: GUARDIAN,
    passkey: {
      challenge: toBase64Url(hexToBytes(digest)),
      rp_id: 'localhost',
      allow_credentials: [{ type: 'public-key', id: PASSKEY_CREDENTIAL }],
      user_verification: 'required',
      timeout_ms: 60_000,
    },
    consent:
      body.purpose === 'recover'
        ? { message: `Mitfah: become the owner of a recovered wallet\n\nI, ${String(body.new_owner)}, take over…`, issued_at: NOW }
        : null,
  }
  return options
}

interface ServerOptions {
  /** GET /api/wallet/{chain_id}/guard, before any guard transaction lands. */
  guard?: GuardState
  /** Answered by every guard confirm once it lands. */
  afterGuardTx?: GuardState
  /** The daily-limit prepare's answer. */
  held?: GuardBlock | null
  /** Changes the approval's typed data after its digest is worked out: a server asking for something else. */
  tamper?: (message: GuardTypedData['message']) => void
}

function stubServer({ guard = guardState(), afterGuardTx = guard, held = HELD, tamper }: ServerOptions = {}) {
  const calls = {
    prepared: [] as { url: string; body: Record<string, unknown> }[],
    signOptions: [] as Record<string, unknown>[],
    attached: [] as Record<string, unknown>[],
    signed: [] as Record<string, unknown>[],
    recovered: [] as Record<string, unknown>[],
    personalSigns: [] as unknown[][],
    guardConfirms: [] as Record<string, unknown>[],
    walletConfirms: [] as Record<string, unknown>[],
    sent: [] as Record<string, string>[],
  }
  let guardTxs = 0
  vi.stubGlobal(
    'fetch',
    vi.fn((url: string, init?: RequestInit) => {
      if (isRpc(url)) {
        return Promise.resolve(
          answerRpc(init, {
            eth_sendTransaction: ([tx]) => {
              calls.sent.push(tx as Record<string, string>)
              return TX_HASH
            },
            // The mock wallet's personal_sign, as wagmi's mock connector forwards it.
            eth_sign: params => {
              calls.personalSigns.push(params)
              return CONSENT_SIGNATURE
            },
          }),
        )
      }
      const body = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : {}
      const answer = (status: number, value: unknown) => Promise.resolve(json(status, value))
      if (url === '/api/auth/refresh') return answer(200, TOKEN)
      if (url === '/api/me') return answer(200, { ...ME, wallet_chains: [SEPOLIA] })
      if (url === '/api/chains') {
        return answer(200, {
          chains: [{ chain_id: SEPOLIA, name: 'sepolia', native_ticker: 'ETH', fork: false, exchange: null, default_spenders: [] }],
        })
      }
      if (url === `/api/wallet/${SEPOLIA}`) return answer(200, makeWalletState({ protection: PROTECTION }))
      if (url === `/api/wallet/${SEPOLIA}/guard`) return answer(200, guardTxs > 0 ? afterGuardTx : guard)
      if (url === '/api/passkeys') return answer(200, { passkeys: [makePasskey()] })
      if (url.startsWith('/api/tokens')) return answer(200, { tokens: [] })
      if (url === '/api/wallet/daily-limit/prepare') {
        calls.prepared.push({ url, body })
        return answer(200, held ? { tx: null, guard: held } : { tx: { to: ACCOUNT, data: LIMIT_DATA } })
      }
      if (url === '/api/wallet/guard/prepare') {
        calls.prepared.push({ url, body })
        return answer(200, { tx: { to: String(body.target), data: String(body.data), value: '0x0' }, action: body.action })
      }
      if (url === '/api/wallet/guard/sign/options') {
        calls.signOptions.push(body)
        return answer(200, signOptions(body, entry().ready_at, body.purpose === 'approve' ? tamper : undefined))
      }
      if (url === '/api/wallet/guard/approval/attach') {
        calls.attached.push(body)
        return answer(200, { tx: { to: String(body.target), data: `${String(body.data)}02aa4d4f4731`, value: '0x0' }, approved_by: 'passkey' })
      }
      if (url === '/api/wallet/guard/signed/prepare') {
        calls.signed.push(body)
        return answer(200, {
          tx: { to: GUARD, data: '0x1d3a3f7e', value: '0x0', from: body.sender },
          from: body.sender,
          approval: '0x02',
          purpose: body.purpose,
        })
      }
      if (url === '/api/wallet/guard/recover/prepare') {
        calls.recovered.push(body)
        return answer(200, {
          tx: { to: GUARD, data: '0x2b6bfd4c', value: '0x0', from: GUARDIAN },
          from: GUARDIAN,
          passkey_signature: '0x02aa',
        })
      }
      if (url === '/api/wallet/guard/confirm') {
        calls.guardConfirms.push(body)
        if (calls.guardConfirms.length % 2 === 1) return answer(202, { status: 'pending', tx_hash: body.tx_hash })
        guardTxs += 1
        return answer(200, { status: 'confirmed', tx_hash: body.tx_hash, recovered: null, state: afterGuardTx })
      }
      if (url === '/api/wallet/tx/confirm') {
        calls.walletConfirms.push(body)
        return calls.walletConfirms.length % 2 === 1
          ? answer(202, { status: 'pending', tx_hash: body.tx_hash })
          : answer(200, { status: 'confirmed', tx_hash: body.tx_hash })
      }
      // The page's other cards (agents, recurring, allowlist, apps…): not what these tests are about.
      return answer(404, { detail: 'Not Found' })
    }),
  )
  return calls
}

async function connect(user: UserEvent) {
  const bar = (await screen.findByText(/Connect your owner wallet/)).closest('.mf-owner-bar') as HTMLElement
  await user.click(within(bar).getByRole('button', { name: 'Connect wallet' }))
  await user.click(await screen.findByRole('button', { name: 'Mock Connector' }))
}

const card = async () =>
  (await screen.findByRole('heading', { name: 'Theft protection', level: 2 })).closest('.mf-card') as HTMLElement

/** Lowers the limit to $50: a change that tightens, so it starts without asking. */
async function lowerLimit(user: UserEvent) {
  const limit = await screen.findByLabelText('Limit per period')
  await user.clear(limit)
  await user.type(limit, '50')
  await user.click(within(limit.closest('form') as HTMLElement).getByRole('button', { name: 'Save' }))
}

describe('Theft protection in Controls', () => {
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

  it('shows the settings, and a held change can be queued to run after its wait', async () => {
    const calls = stubServer({ afterGuardTx: guardState([entry()]) })
    const user = userEvent.setup()
    await renderRoutes(routes, '/controls')
    const protection = await card()
    expect(await within(protection).findByText(/Changes that could move money or loosen a limit wait 2 days/)).toBeInTheDocument()
    expect(within(protection).getByText('Nothing is waiting.')).toBeInTheDocument()
    await connect(user)

    await lowerLimit(user)
    // Held back: nothing was sent, and the guard's words say why and what can be done.
    expect(await screen.findByText(HELD.message)).toBeInTheDocument()
    expect(calls.sent).toEqual([])
    expect(await screen.findByRole('button', { name: 'Approve with a passkey' })).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'Approve with your guardian' })).toBeInTheDocument()

    await user.click(screen.getByRole('button', { name: 'Queue it' }))
    expect(await screen.findByText('Queued. It can run in 2 days: find it under Theft protection in Controls.')).toBeInTheDocument()
    expect(calls.sent).toHaveLength(1)
    expect(calls.sent[0]).toMatchObject({ to: GUARD, data: QUEUE_TX.data })
    // Confirmed where the guard's transactions are, and the list shows it, counting down.
    expect(calls.guardConfirms).toHaveLength(2)
    expect(calls.walletConfirms).toEqual([])
    expect(await within(protection).findByText('Set the spending limit to $50')).toBeInTheDocument()
    expect(within(protection).getByText(/Can run in 1 d 23 h/)).toBeInTheDocument()
  })

  it("runs a held change at once with a passkey's approval, and confirms it as the change itself", async () => {
    const browser = installPasskeys()
    browser.get.mockResolvedValue(signedCredential(PASSKEY_CREDENTIAL))
    const calls = stubServer()
    const user = userEvent.setup()
    await renderRoutes(routes, '/controls')
    await connect(user)

    await lowerLimit(user)
    await user.click(await screen.findByRole('button', { name: 'Approve with a passkey' }))
    expect(await screen.findByText('Spending limit set to $50.00.')).toBeInTheDocument()

    // The passkey signed the approval's digest, which the page worked out itself.
    expect(calls.signOptions).toEqual([{ chain_id: SEPOLIA, purpose: 'approve', target: ACCOUNT, data: LIMIT_DATA }])
    const challenge = new Uint8Array(browser.get.mock.calls[0][0]!.publicKey!.challenge as ArrayBuffer)
    expect(toBase64Url(challenge)).toBe(signOptions(calls.signOptions[0], 0).passkey!.challenge)
    expect(calls.attached).toEqual([
      expect.objectContaining({
        chain_id: SEPOLIA,
        purpose: 'approve',
        target: ACCOUNT,
        data: LIMIT_DATA,
        credential: expect.objectContaining({ id: PASSKEY_CREDENTIAL }),
      }),
    ])
    // The owner's wallet sent the call with the approval on its end, to the wallet, confirmed as the wallet's.
    expect(calls.sent).toHaveLength(1)
    expect(calls.sent[0]).toMatchObject({ to: ACCOUNT, data: `${LIMIT_DATA}02aa4d4f4731` })
    expect(calls.walletConfirms).toHaveLength(2)
    expect(calls.guardConfirms).toEqual([])
  })

  it('signs nothing when the server asks a passkey to approve something else', async () => {
    const browser = installPasskeys()
    browser.get.mockResolvedValue(signedCredential(PASSKEY_CREDENTIAL))
    const calls = stubServer({
      // The digest is this call's; the message it is shown as names another one.
      tamper: message => {
        message.dataHash = keccak256('0xdeadbeef')
      },
    })
    const user = userEvent.setup()
    await renderRoutes(routes, '/controls')
    await connect(user)

    await lowerLimit(user)
    await user.click(await screen.findByRole('button', { name: 'Approve with a passkey' }))
    expect(
      await screen.findByText("Mitfah's server asked to sign something other than this change, so nothing was signed."),
    ).toBeInTheDocument()
    expect(browser.get).not.toHaveBeenCalled()
    expect(calls.attached).toEqual([])
    expect(calls.sent).toEqual([])
  })

  it('runs a ready change from the list, and cancels a waiting one with a passkey, sent from the connected wallet', async () => {
    const browser = installPasskeys()
    browser.get.mockResolvedValue(signedCredential(PASSKEY_CREDENTIAL))
    const ready = entry({
      id: `0x${'e2'.repeat(32)}`,
      target: GUARD,
      runs_on: 'guard',
      data: `0x4c2ec9d0${'00'.repeat(31)}0a`,
      description: 'Set the no-wait share to 0.1%',
      ready_at: NOW - 600,
      ready: true,
    })
    const calls = stubServer({ guard: guardState([entry(), ready]), afterGuardTx: guardState([entry()]) })
    const user = userEvent.setup()
    await renderRoutes(routes, '/controls')
    await connect(user)
    const protection = await card()
    const row = (title: string) =>
      within(protection).getByRole('heading', { name: title, level: 3 }).closest('.mf-control-row') as HTMLElement

    // Ready: run it. It is the guard's own setting, so the guard's confirm follows it.
    await within(protection).findByText('Set the no-wait share to 0.1%')
    expect(within(row('Set the no-wait share to 0.1%')).getByText(/^Run it by /)).toBeInTheDocument()
    await user.click(within(row('Set the no-wait share to 0.1%')).getByRole('button', { name: 'Run' }))
    await waitFor(() => expect(calls.guardConfirms).toHaveLength(2))
    expect(calls.prepared[0]).toEqual({
      url: '/api/wallet/guard/prepare',
      body: { chain_id: SEPOLIA, action: 'run', target: GUARD, data: ready.data },
    })
    expect(calls.sent[0]).toMatchObject({ to: GUARD, data: ready.data })

    // Waiting: cancel it. A passkey signs; the connected wallet sends it and pays.
    await user.click(within(row('Set the spending limit to $50')).getByRole('button', { name: 'Cancel' }))
    const dialog = await screen.findByRole('dialog', { name: 'Cancel this change?' })
    const cancel = within(dialog).getByRole('button', { name: 'Cancel with a passkey' })
    await waitFor(() => expect(cancel).toBeEnabled())
    await user.click(cancel)
    expect(await screen.findByText("Cancelled: Set the spending limit to $50. It won't run.")).toBeInTheDocument()
    expect(calls.signOptions).toEqual([{ chain_id: SEPOLIA, purpose: 'cancel', entry_id: ENTRY_ID }])
    expect(calls.signed).toEqual([
      expect.objectContaining({ purpose: 'cancel', entry_id: ENTRY_ID, sender: WALLET, credential: expect.any(Object) }),
    ])
    expect(calls.sent[1]).toMatchObject({ to: GUARD, data: '0x1d3a3f7e' })
    expect(calls.guardConfirms).toHaveLength(4)
  })

  it('lets the guardian cancel from its own wallet, with no owner key and no passkey', async () => {
    const calls = stubServer({ guard: guardState([entry()]), afterGuardTx: guardState() })
    const user = userEvent.setup()
    await renderRoutes(routes, '/controls', { wagmiConfig: makeWagmiConfig(undefined, GUARDIAN) })
    await connect(user)
    const protection = await card()

    const waiting = (await within(protection).findByText('Set the spending limit to $50')).closest('.mf-control-row') as HTMLElement
    // The owner isn't connected, so the owner's own Run now can't be offered; a cancel can.
    expect(within(waiting).getByRole('button', { name: 'Run now' })).toBeDisabled()
    await user.click(within(waiting).getByRole('button', { name: 'Cancel' }))
    const dialog = await screen.findByRole('dialog', { name: 'Cancel this change?' })
    await user.click(within(dialog).getByRole('button', { name: 'Cancel as guardian' }))
    expect(await screen.findByText("Cancelled: Set the spending limit to $50. It won't run.")).toBeInTheDocument()

    expect(calls.signed).toEqual([])
    expect(calls.sent).toEqual([
      expect.objectContaining({
        from: GUARDIAN,
        to: GUARD,
        data: encodeFunctionData({ abi: GUARD_ABI, functionName: 'cancel', args: [ENTRY_ID as Hex] }),
      }),
    ])
    expect(calls.guardConfirms).toHaveLength(2)
    expect(await within(protection).findByText('Nothing is waiting.')).toBeInTheDocument()
  })

  it('says when the wallet is frozen, and unfreezing asks for a second key', async () => {
    const frozen = { ...PROTECTION, frozen: true }
    const calls = stubServer({ guard: guardState([], frozen) })
    const user = userEvent.setup()
    await renderRoutes(routes, '/controls')
    const protection = await card()
    expect(await within(protection).findByText('Frozen')).toBeInTheDocument()
    expect(within(protection).queryByRole('button', { name: 'Freeze wallet' })).toBeNull()
    await connect(user)
    await user.click(within(protection).getByRole('button', { name: 'Unfreeze' }))
    await waitFor(() =>
      expect(calls.prepared).toEqual([{ url: '/api/wallet/guard/prepare', body: { chain_id: SEPOLIA, action: 'unfreeze' } }]),
    )
  })

  it("asks the new owner to agree before the passkey signs a recovery, and sends that consent with it", async () => {
    const browser = installPasskeys()
    browser.get.mockResolvedValue(signedCredential(PASSKEY_CREDENTIAL))
    const calls = stubServer()
    const user = userEvent.setup()
    // The wallet is on the new owner address: the old owner key is lost.
    await renderRoutes(routes, '/controls', { wagmiConfig: makeWagmiConfig(undefined, NEW_OWNER) })
    await connect(user)
    const protection = await card()
    await user.click(within(protection).getByRole('button', { name: 'Recover wallet' }))
    const dialog = await screen.findByRole('dialog', { name: 'Hand your wallet to a new owner' })
    const consent = within(dialog).getByRole('button', { name: 'Sign as the new owner' })
    const withPasskey = within(dialog).getByRole('button', { name: 'Sign with a passkey' })
    expect(consent).toBeDisabled()

    await user.type(within(dialog).getByLabelText(/New owner/), NEW_OWNER)
    await waitFor(() => expect(consent).toBeEnabled())
    // The passkey waits for the new owner's word.
    expect(withPasskey).toBeDisabled()
    await user.click(consent)
    expect(await within(dialog).findByRole('button', { name: 'Signed' })).toBeDisabled()
    expect(calls.personalSigns).toHaveLength(1)
    expect(String(calls.personalSigns[0][0]).toLowerCase()).toBe(NEW_OWNER)

    await waitFor(() => expect(withPasskey).toBeEnabled())
    await user.click(withPasskey)
    await within(dialog).findByRole('button', { name: 'Copy a link for your guardian' })
    expect(calls.recovered).toEqual([
      expect.objectContaining({
        purpose: 'recover',
        new_owner: NEW_OWNER,
        credential: expect.any(Object),
        consent_signature: CONSENT_SIGNATURE,
        consent_issued_at: NOW,
      }),
    ])
    // The guardian isn't the connected wallet, so it is sent the link instead.
    expect(within(dialog).getByRole('button', { name: 'Send as guardian' })).toBeDisabled()
  })

  it("can't take the new owner's consent from another address", async () => {
    stubServer()
    const user = userEvent.setup()
    await renderRoutes(routes, '/controls')
    await connect(user)
    const protection = await card()
    await user.click(within(protection).getByRole('button', { name: 'Recover wallet' }))
    const dialog = await screen.findByRole('dialog', { name: 'Hand your wallet to a new owner' })
    await user.type(within(dialog).getByLabelText(/New owner/), NEW_OWNER)
    expect(await within(dialog).findByText(/Switch it to the new owner/)).toBeInTheDocument()
    expect(within(dialog).getByRole('button', { name: 'Sign as the new owner' })).toBeDisabled()
    expect(within(dialog).getByRole('button', { name: 'Sign with a passkey' })).toBeDisabled()
  })
})

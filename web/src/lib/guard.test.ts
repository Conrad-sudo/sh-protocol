import { describe, expect, it } from 'vitest'
import { hexToBytes, keccak256, type Hex } from 'viem'
import type { GuardTypedData, SignOptions } from '../api/types'
import {
  checkApprovedTx,
  checkSignOptions,
  confirmWithFor,
  formatShare,
  formatWait,
  guardianProblem,
  newOwnerProblem,
} from './guard'
import { toBase64Url } from './passkey'

const SEPOLIA = 11155111
const GUARD = '0x9999999999999999999999999999999999999999'
const WALLET = '0x2222222222222222222222222222222222222222'
const OWNER = '0x1111111111111111111111111111111111111111'
/** setDailyLimit-shaped calldata: what the approval below is for. */
const DATA: Hex = `0x6a7f2a6d${'00'.repeat(31)}01`
const DEADLINE = 1_900_000_000

/*
 * Digests worked out by the server (app/owner_guard.py typed_digest), which app/tests/test_guard_anvil.py
 * checks against the guard's own digest views. The web app must reach the same ones, or a passkey
 * would sign what the guard can't check.
 */
const DIGESTS = {
  approve: '0x1e8117bcbf7eaffd9d4bfdcef5f13e805890365df3aa860bb9e586c19802a53a',
  cancel: '0x89521fb83505a250a5af9383bc441b03e8d86e0b3afebbc10d36ceb272f1b4d4',
  freeze: '0x71f3675764adf1235d48e4041dcefdb211faa96e825d9494d874cb95373157da',
  recover: '0x00168c14d0704803aa5f1e81e49c0440babf0d9babb418f2d113538d6ad03333',
}

const DOMAIN_TYPE = [
  { name: 'name', type: 'string' },
  { name: 'version', type: 'string' },
  { name: 'chainId', type: 'uint256' },
  { name: 'verifyingContract', type: 'address' },
]

function typed(primaryType: GuardTypedData['primaryType'], fields: { name: string; type: string }[], message: GuardTypedData['message']) {
  return {
    types: { EIP712Domain: DOMAIN_TYPE, [primaryType]: fields },
    primaryType,
    domain: { name: 'OwnerGuard', version: '1', chainId: SEPOLIA, verifyingContract: GUARD },
    message,
  } satisfies GuardTypedData
}

const APPROVE = typed(
  'Approve',
  [
    { name: 'account', type: 'address' },
    { name: 'target', type: 'address' },
    { name: 'dataHash', type: 'bytes32' },
    { name: 'deadline', type: 'uint48' },
  ],
  { account: WALLET, target: WALLET, dataHash: keccak256(DATA), deadline: DEADLINE },
)

/** POST /api/wallet/guard/sign/options as the server answers it, for `typed_data`. */
function options(purpose: SignOptions['purpose'], typedData: GuardTypedData, digest: string): SignOptions {
  return {
    purpose,
    deadline: DEADLINE,
    digest,
    typed_data: typedData,
    guardian: null,
    passkey: {
      challenge: toBase64Url(hexToBytes(digest as `0x${string}`)),
      rp_id: 'localhost',
      allow_credentials: [],
      user_verification: 'required',
      timeout_ms: 60_000,
    },
    consent: null,
  }
}

describe('theft protection in words', () => {
  it('says a wait the way it was chosen', () => {
    expect(formatWait(3_600)).toBe('1 hour')
    expect(formatWait(86_400)).toBe('1 day')
    expect(formatWait(172_800)).toBe('2 days')
    expect(formatWait(129_600)).toBe('36 hours')
  })

  it('says a share as a percentage', () => {
    expect(formatShare(100)).toBe('1%')
    expect(formatShare(50)).toBe('0.5%')
    expect(formatShare(1_000)).toBe('10%')
  })

  it('confirms each change where its contract is confirmed', () => {
    expect(confirmWithFor({ kind: 'guard', action: 'set_wait', waitSecs: 3_600 })).toBe('guard')
    expect(confirmWithFor({ kind: 'guard', action: 'run', target: WALLET, data: DATA, runsOn: 'wallet' })).toBeUndefined()
    expect(confirmWithFor({ kind: 'guard', action: 'run', target: GUARD, data: DATA, runsOn: 'guard' })).toBe('guard')
    expect(confirmWithFor({ kind: 'guard', action: 'run', target: WALLET, data: DATA, runsOn: 'agents' })).toBe('agents')
    expect(confirmWithFor({ kind: 'agent', action: 'remove', agent: WALLET })).toBe('agents')
    expect(confirmWithFor({ kind: 'pause' })).toBeUndefined()
  })

  it('refuses a guardian that is the owner, the wallet or nobody', () => {
    expect(guardianProblem(OWNER, OWNER, WALLET)).toMatch(/can't be your owner address/)
    expect(guardianProblem(WALLET, OWNER, WALLET)).toMatch(/can't be the wallet itself/)
    expect(guardianProblem(`0x${'0'.repeat(40)}`, OWNER, WALLET)).toMatch(/zero address/)
    expect(guardianProblem('0x1234', OWNER, WALLET)).toMatch(/40 more characters/)
    expect(guardianProblem(` ${'0x4444444444444444444444444444444444444444'} `, OWNER, WALLET)).toBeNull()
  })

  it('refuses a new owner that is the wallet or its guardian', () => {
    const guardian = '0x4444444444444444444444444444444444444444'
    expect(newOwnerProblem(WALLET, WALLET, guardian)).toMatch(/can't own itself/)
    expect(newOwnerProblem(guardian, WALLET, guardian)).toMatch(/can't be your guardian/)
    expect(newOwnerProblem('0x5555555555555555555555555555555555555555', WALLET, guardian)).toBeNull()
  })
})

describe('checking what a second key signs', () => {
  const approve = { purpose: 'approve', account: WALLET, target: WALLET, data: DATA } as const

  it("reaches the server's digest for each of the four kinds", () => {
    expect(() => checkSignOptions(options('approve', APPROVE, DIGESTS.approve), approve, SEPOLIA, GUARD)).not.toThrow()
    const id = `0x${'ab'.repeat(32)}`
    const cancel = typed(
      'Cancel',
      [
        { name: 'id', type: 'bytes32' },
        { name: 'readyAt', type: 'uint48' },
        { name: 'deadline', type: 'uint48' },
      ],
      { id, readyAt: 1_899_990_000, deadline: DEADLINE },
    )
    expect(() =>
      checkSignOptions(options('cancel', cancel, DIGESTS.cancel), { purpose: 'cancel', entryId: id }, SEPOLIA, GUARD),
    ).not.toThrow()
    const freeze = typed(
      'Freeze',
      [
        { name: 'account', type: 'address' },
        { name: 'epoch', type: 'uint40' },
        { name: 'deadline', type: 'uint48' },
      ],
      { account: WALLET, epoch: 3, deadline: DEADLINE },
    )
    expect(() =>
      checkSignOptions(options('freeze', freeze, DIGESTS.freeze), { purpose: 'freeze', account: WALLET }, SEPOLIA, GUARD),
    ).not.toThrow()
    const newOwner = '0x5555555555555555555555555555555555555555'
    const recover = typed(
      'Recover',
      [
        { name: 'account', type: 'address' },
        { name: 'newOwner', type: 'address' },
        { name: 'epoch', type: 'uint40' },
        { name: 'deadline', type: 'uint48' },
      ],
      { account: WALLET, newOwner, epoch: 3, deadline: DEADLINE },
    )
    expect(() =>
      checkSignOptions(
        options('recover', recover, DIGESTS.recover),
        { purpose: 'recover', account: WALLET, newOwner },
        SEPOLIA,
        GUARD,
      ),
    ).not.toThrow()
  })

  it("refuses a digest that is not the typed data's own", () => {
    const wrong = options('approve', APPROVE, DIGESTS.freeze)
    expect(() => checkSignOptions(wrong, approve, SEPOLIA, GUARD)).toThrow(/asked to sign something other/)
  })

  it('refuses a passkey challenge that is not the digest', () => {
    const answer = options('approve', APPROVE, DIGESTS.approve)
    answer.passkey!.challenge = toBase64Url(hexToBytes(DIGESTS.cancel as `0x${string}`))
    expect(() => checkSignOptions(answer, approve, SEPOLIA, GUARD)).toThrow(/asked to sign something other/)
  })

  it('refuses typed data for another call, wallet, network or guard', () => {
    const good = options('approve', APPROVE, DIGESTS.approve)
    expect(() => checkSignOptions(good, { ...approve, data: `${DATA.slice(0, -2)}02` }, SEPOLIA, GUARD)).toThrow()
    expect(() => checkSignOptions(good, { ...approve, account: OWNER }, SEPOLIA, GUARD)).toThrow()
    expect(() => checkSignOptions(good, approve, 1, GUARD)).toThrow()
    expect(() => checkSignOptions(good, approve, SEPOLIA, OWNER)).toThrow()
    expect(() => checkSignOptions(good, { purpose: 'freeze', account: WALLET }, SEPOLIA, GUARD)).toThrow()
  })

  it('sends an approved call only to its contract, starting with the call itself', () => {
    expect(() => checkApprovedTx({ to: WALLET, data: `${DATA}02abcdef4d4f4731` }, WALLET, DATA)).not.toThrow()
    expect(() => checkApprovedTx({ to: GUARD, data: `${DATA}02abcdef4d4f4731` }, WALLET, DATA)).toThrow()
    expect(() => checkApprovedTx({ to: WALLET, data: `0xdeadbeef${DATA.slice(2)}` }, WALLET, DATA)).toThrow()
  })
})

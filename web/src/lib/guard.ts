import { hashTypedData, hexToBytes, isAddressEqual, keccak256, type Hex, type TypedDataDefinition } from 'viem'
import type { GuardRunsOn, GuardTypedData, OwnerAction, PreparedTx, SignOptions } from '../api/types'
import { addressProblem } from './contacts'
import { toBase64Url } from './passkey'

/*
 * Theft protection for the owner key, from the web app's side (the guard's rules are in
 * src/OwnerGuard.sol, the server's in app/owner_guard.py). With it on, an owner change that could
 * move money or loosen a limit waits, or runs at once with a second key's approval: a passkey the
 * wallet trusts, or the guardian's wallet.
 */

/** Whether `a` is the string `b`, ignoring case: how addresses and hashes are compared here. */
export const same = (a: unknown, b: string | null | undefined) =>
  typeof a === 'string' && typeof b === 'string' && a.toLowerCase() === b.toLowerCase()

/** The waits offered, from the guard's shortest (1 hour) up. It allows up to 30 days. */
export const WAIT_CHOICES = [
  { label: '1 hour', value: 3_600 },
  { label: '1 day', value: 86_400 },
  { label: '2 days', value: 172_800 },
  { label: '7 days', value: 604_800 },
]
/** What a new wallet's protection waits unless the user picks another. */
export const DEFAULT_WAIT_SECS = 172_800

/** The no-wait shares offered, in basis points (100 = 1%). */
export const NO_WAIT_CHOICES = [
  { label: 'None', value: 0 },
  { label: '1%', value: 100 },
  { label: '5%', value: 500 },
  { label: '10%', value: 1_000 },
]
export const DEFAULT_NO_WAIT_BPS = 100

/**
 * How long a new owner's consent to a recovery is taken, from its `issued_at` (the server's
 * SIGNATURE_TTL_SECS), less a margin for the round trip: older, it is signed again.
 */
export const CONSENT_USABLE_SECS = 30 * 60 - 120

/** A wait in words: "1 hour", "2 days", "36 hours". */
export function formatWait(seconds: number): string {
  const plural = (n: number, unit: string) => `${n} ${unit}${n === 1 ? '' : 's'}`
  if (seconds >= 86_400 && seconds % 86_400 === 0) return plural(seconds / 86_400, 'day')
  if (seconds >= 3_600 && seconds % 3_600 === 0) return plural(seconds / 3_600, 'hour')
  return plural(Math.round(seconds / 60), 'minute')
}

/** A share in basis points as a percentage: 100 → "1%", 50 → "0.5%". */
export function formatShare(bps: number): string {
  return `${Number((bps / 100).toFixed(2))}%`
}

/** Where a change on `runsOn` is confirmed: the confirm endpoint each contract's calls go through. */
export function confirmForRunsOn(runsOn: GuardRunsOn): ConfirmWith {
  return runsOn === 'wallet' ? undefined : runsOn
}

/**
 * The endpoint a confirmed owner action is waited for through (hooks/useOwnerAction.tsx): `session`
 * for a device's passkey, `recurring` and `agents` for the modules, `contacts` for voiding contact
 * signatures, `guard` for the guard's own transactions; undefined for the rest (the wallet's own).
 */
export type ConfirmWith = 'session' | 'recurring' | 'agents' | 'contacts' | 'guard' | undefined

export function confirmWithFor(action: OwnerAction): ConfirmWith {
  switch (action.kind) {
    case 'session':
      return 'session'
    case 'recurring':
      return 'recurring'
    case 'void-contacts':
      return 'contacts'
    case 'agent':
      return 'agents'
    case 'guard':
      return action.action === 'run' ? confirmForRunsOn(action.runsOn) : 'guard'
    default:
      return undefined
  }
}

/**
 * An added agent's name, which its confirm sends to Mitfah (the chain never sees it): the action's
 * own, or, for a waiting add run from the list, the one kept when it was queued.
 */
export function addedAgentName(action: OwnerAction): string | undefined {
  if (action.kind === 'agent' && action.action === 'add') return action.name
  if (action.kind === 'guard' && action.action === 'run' && action.runsOn === 'agents' && action.entryId) {
    return queuedName(action.entryId)
  }
  return undefined
}

/** Whose key the address is, for the zero address's message. */
const ZERO = /^0x0{40}$/i

/** What is wrong with `value` (trimmed here) as the guardian, or null. */
export function guardianProblem(value: string, owner: string, wallet?: string): string | null {
  const address = value.trim()
  if (ZERO.test(address)) return "That's the zero address: nobody holds its key."
  const problem = addressProblem(address)
  if (problem) return problem
  if (same(address, owner)) return "Your guardian can't be your owner address: whoever steals that key would have both."
  if (wallet && same(address, wallet)) return "Your guardian can't be the wallet itself."
  return null
}

/** What is wrong with `value` (trimmed here) as the address a recovery hands the wallet to, or null. */
export function newOwnerProblem(value: string, wallet: string, guardian: string | null): string | null {
  const address = value.trim()
  if (ZERO.test(address)) return "That's the zero address: nobody holds its key."
  const problem = addressProblem(address)
  if (problem) return problem
  if (same(address, wallet)) return "The wallet can't own itself."
  if (guardian && same(address, guardian)) return "The new owner can't be your guardian: it has to be a new key."
  return null
}

// ── Names of agents added by a queued change ─────────────────────────────────

/*
 * An agent's name is Mitfah's, sent with the confirm of the transaction that adds it. A queued add
 * runs days later, from the waiting list, so the name is kept in this browser until then, by the
 * change's id. Only a convenience: lost, the agent is added unnamed and can be renamed.
 */
const QUEUED_NAMES_KEY = 'mitfah-queued-agent-names'

function readQueuedNames(): Record<string, string> {
  try {
    const parsed: unknown = JSON.parse(localStorage.getItem(QUEUED_NAMES_KEY) ?? '{}')
    return parsed && typeof parsed === 'object' ? (parsed as Record<string, string>) : {}
  } catch {
    return {}
  }
}

export function rememberQueuedName(entryId: string, name: string) {
  try {
    localStorage.setItem(QUEUED_NAMES_KEY, JSON.stringify({ ...readQueuedNames(), [entryId.toLowerCase()]: name }))
  } catch {
    // Storage blocked: the agent is added unnamed.
  }
}

/** The name kept for the agent a waiting change adds, if any. */
export function queuedName(entryId: string): string | undefined {
  return readQueuedNames()[entryId.toLowerCase()]
}

// ── Checking what a second key signs ─────────────────────────────────────────

/** What the user asked a second key to sign for, to check the server's typed data against. */
export type Expected =
  | { purpose: 'approve'; account: string; target: string; data: string }
  | { purpose: 'cancel'; entryId: string }
  | { purpose: 'freeze'; account: string }
  | { purpose: 'recover'; account: string; newOwner: string }

const PRIMARY = { approve: 'Approve', cancel: 'Cancel', freeze: 'Freeze', recover: 'Recover' } as const

/** The typed data as viem signs and hashes it. */
export function typedDataDefinition(typed: GuardTypedData): TypedDataDefinition {
  return {
    domain: { ...typed.domain, verifyingContract: typed.domain.verifyingContract as Hex },
    types: typed.types,
    primaryType: typed.primaryType,
    message: typed.message,
  } as unknown as TypedDataDefinition
}

/**
 * Checks that the server's sign options ask exactly for `expected`, on `chainId`'s guard, before any
 * key signs: the right kind of signature, the right wallet and call (the approved call's hash is
 * worked out here), and a digest -- the passkey's challenge -- that is this typed data's own,
 * recomputed here. A passkey signs the digest blind, so this is what stands between it and a server
 * that asks for something else.
 *
 * @param guard  The wallet's guard, when the page knows it.
 * @throws Error, written for the user, on any mismatch.
 */
export function checkSignOptions(options: SignOptions, expected: Expected, chainId: number, guard?: string | null) {
  const typed = options.typed_data
  const message = typed.message
  const fail = () => {
    throw new Error("Mitfah's server asked to sign something other than this change, so nothing was signed.")
  }
  if (options.purpose !== expected.purpose || typed.primaryType !== PRIMARY[expected.purpose]) fail()
  if (typed.domain.name !== 'OwnerGuard' || typed.domain.version !== '1' || typed.domain.chainId !== chainId) fail()
  if (guard && !same(typed.domain.verifyingContract, guard)) fail()
  if (Number(message.deadline) !== options.deadline) fail()
  switch (expected.purpose) {
    case 'approve':
      if (!same(message.account, expected.account) || !same(message.target, expected.target)) fail()
      if (!same(message.dataHash, keccak256(expected.data as Hex))) fail()
      break
    case 'cancel':
      if (!same(message.id, expected.entryId)) fail()
      break
    case 'freeze':
      if (!same(message.account, expected.account)) fail()
      break
    case 'recover':
      if (!same(message.account, expected.account) || !same(message.newOwner, expected.newOwner)) fail()
      break
  }
  const digest = hashTypedData(typedDataDefinition(typed))
  if (digest.toLowerCase() !== options.digest.toLowerCase()) fail()
  if (options.passkey && options.passkey.challenge !== toBase64Url(hexToBytes(digest))) fail()
}

/**
 * Checks an approved call before the owner's wallet sends it: to the contract the change runs on, and
 * starting with exactly the call that was approved (the approval rides on its end).
 */
export function checkApprovedTx(tx: PreparedTx, target: string, data: string) {
  if (!isAddressEqual(tx.to as Hex, target as Hex) || !tx.data.toLowerCase().startsWith(data.toLowerCase())) {
    throw new Error("Mitfah's server built a different transaction than the one approved, so nothing was sent.")
  }
}

/** Checks a second key's guard transaction before it is sent: to the wallet's guard, from the expected address. */
export function checkGuardTx(tx: PreparedTx, guard: string, from?: string) {
  if (!isAddressEqual(tx.to as Hex, guard as Hex) || (from && tx.from && !isAddressEqual(tx.from as Hex, from as Hex))) {
    throw new Error("Mitfah's server built a transaction to somewhere else, so nothing was sent.")
  }
}

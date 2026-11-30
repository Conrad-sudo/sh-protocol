import { ApiError, apiFetch } from './client'
import type {
  AttachedApproval,
  GuardConfirmResult,
  GuardSignRequest,
  GuardState,
  PasskeyAssertionJSON,
  RecoverTx,
  SecondKeyAnswer,
  SignedGuardTx,
  SignOptions,
} from './types'

/*
 * Theft protection for the owner key (app/routes/guard.py). The owner's own guard transactions go
 * through prepareOwnerAction like every owner change (kind 'guard'); these are the rest: the state,
 * what a second key signs, and the transactions its signature makes.
 */

/** The wallet's theft protection on `chainId`: settings, waiting changes, latest events. Null without a wallet there. */
export async function fetchGuard(chainId: number, signal?: AbortSignal): Promise<GuardState | null> {
  try {
    return await apiFetch<GuardState>(`/api/wallet/${chainId}/guard`, { signal })
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null
    throw error
  }
}

/**
 * What a second key signs for `request`, and the passkey prompt for it (null when no passkey of the
 * account is on this wallet). Its deadline is half an hour off.
 */
export function fetchSignOptions(chainId: number, request: GuardSignRequest, signal?: AbortSignal) {
  return apiFetch<SignOptions>('/api/wallet/guard/sign/options', {
    method: 'POST',
    body: { chain_id: chainId, ...request },
    signal,
  })
}

/**
 * The owner's call with a second key's approval on its end: the transaction that runs it now, for the
 * owner's wallet to send. Test-run first, so an approval the guard won't take is refused here.
 */
export function attachApproval(
  chainId: number,
  request: { target: string; data: string },
  deadline: number,
  answer: SecondKeyAnswer,
) {
  return apiFetch<AttachedApproval>('/api/wallet/guard/approval/attach', {
    method: 'POST',
    body: { chain_id: chainId, purpose: 'approve', ...request, deadline, ...answer },
  })
}

/**
 * A second key's cancel or freeze, built for `sender` (the connected wallet) to send. That wallet pays
 * the network fee: Mitfah sends nothing.
 */
export function prepareSigned(
  chainId: number,
  request: { purpose: 'cancel'; entry_id: string } | { purpose: 'freeze' },
  deadline: number,
  answer: SecondKeyAnswer,
  sender: string,
) {
  return apiFetch<SignedGuardTx>('/api/wallet/guard/signed/prepare', {
    method: 'POST',
    body: { chain_id: chainId, ...request, deadline, ...answer, sender },
  })
}

/**
 * The recovery the guardian sends, with the passkey's half signed. The new owner's consent comes too:
 * Mitfah keeps it, and moves this account to the new owner once the recovery lands.
 */
export function prepareRecover(
  chainId: number,
  newOwner: string,
  deadline: number,
  credential: PasskeyAssertionJSON,
  consent: { signature: string; issued_at: number },
) {
  return apiFetch<RecoverTx>('/api/wallet/guard/recover/prepare', {
    method: 'POST',
    body: {
      chain_id: chainId,
      purpose: 'recover',
      new_owner: newOwner,
      deadline,
      credential,
      consent_signature: consent.signature,
      consent_issued_at: consent.issued_at,
    },
  })
}

/**
 * Waits for a transaction to the wallet's guard, whoever sent it, and records what it did. Answers
 * `pending` (HTTP 202) until it has mined.
 */
export function confirmGuardTx(body: { chain_id: number; tx_hash: string }, signal?: AbortSignal) {
  return apiFetch<GuardConfirmResult>('/api/wallet/guard/confirm', { method: 'POST', body, signal })
}

import { useEffect, useEffectEvent, useRef, useState } from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { Message, useToaster } from 'rsuite'
import { useConnection, useSendTransaction, useSwitchChain } from 'wagmi'
import { ApiError } from '../api/client'
import { confirmGuardTx } from '../api/guard'
import {
  confirmAgentTx,
  confirmOwnerTx,
  confirmRecurringTx,
  confirmSessionTx,
  confirmVoidContactsTx,
  prepareOwnerAction,
} from '../api/wallet'
import type {
  Agents,
  GuardBlock,
  GuardState,
  OwnerAction,
  PreparedOwnerTx,
  PreparedTx,
  RecurringPayments,
  SessionBlock,
  WalletState,
} from '../api/types'
import { useAuth } from '../auth/useAuth'
import { addedAgentName, confirmWithFor, type ConfirmWith } from '../lib/guard'
import {
  errorText,
  GIVE_UP_MS,
  isUserRejection,
  POLL_GAP_MS,
  RECHECK_MS,
  REQUEST_TIMEOUT_MS,
  sleep,
  timeoutSignal,
  toTxRequest,
  UNSEEN_GRACE_MS,
} from '../lib/tx'
import { chainName, isSupportedChainId } from '../wallet/chains'

export type OwnerTxPhase =
  | 'idle'
  | 'preparing'
  | 'switching'
  | 'signing'
  | 'confirming'
  | 'done'
  | 'cancelled'
  /** The user stopped waiting before the wallet answered; it may still send, and then it's picked up. */
  | 'abandoned'
  | 'error'
  /**
   * Theft protection holds the change back: `guard` says why, and the ways forward (queue it, or run
   * it now with a second key's approval) start from it. Nothing was sent.
   */
  | 'held'

export interface OwnerTxState {
  phase: OwnerTxPhase
  /** The control that started it, so only that one shows progress. */
  key?: string
  /** The network the transaction is for. */
  chainId?: number
  txHash?: string
  error?: string
  /** Sent but not confirmed yet: "Check again" waits for the same transaction. */
  canResume?: boolean
  /** `held` only: what the guard said, and the request it holds back. */
  guard?: GuardBlock
  request?: OwnerTxRequest
  /** `held` only: the last way tried was declined in the wallet, so nothing was sent. */
  declined?: boolean
}

export interface OwnerTxRequest {
  /** Names the control, e.g. `pause` or `watched:usdc`. */
  key: string
  action: OwnerAction
  /** Shown once the network confirms, e.g. "Wallet paused." */
  success: string
}

/**
 * A transaction built elsewhere, sent from the owner's wallet like any owner change: the queue of a
 * held change, the change itself with a second key's approval on its end, a waiting change's run.
 */
export interface OwnerTxSubmission {
  key: string
  tx: PreparedTx
  success: string
  /** The endpoint it is confirmed through (lib/guard.ts confirmWithFor); the wallet's own when absent. */
  confirmWith?: ConfirmWith
  /** An added agent's name, sent with its confirm. */
  name?: string
  /** The hold it answers: shown again, with what went wrong, if the wallet doesn't send it. */
  hold?: { guard: GuardBlock; request: OwnerTxRequest }
}

interface PendingOwnerTx {
  chainId: number
  txHash: string
  key: string
  success: string
  /**
   * `session` for a device's passkey, `recurring` for a recurring payment, `agents` for a trading
   * agent, `contacts` for the contact signatures and `guard` for theft protection, which have confirm
   * endpoints of their own; absent for the rest.
   */
  confirmWith?: Exclude<ConfirmWith, undefined>
  /** An added agent's name, sent with its confirm: kept here so a reload still names it. */
  name?: string
  /** When the wallet handed the hash back (ms). Every wait is measured from it, not from a page visit. */
  sentAt: number
  /** The network still hadn't seen it after UNSEEN_GRACE_MS: kept only for "Check again". */
  lost?: boolean
}

type PollOutcome = { kind: 'confirmed' } | { kind: 'failed'; error: unknown } | { kind: 'stale' }

const BUSY: OwnerTxPhase[] = ['preparing', 'switching', 'signing', 'confirming']
/** Waiting on the API or the wallet, before any transaction exists: "Stop waiting" ends these. */
const BEFORE_SEND: OwnerTxPhase[] = ['preparing', 'switching', 'signing']
/** Sent when a stored transaction needs a page to wait for it: the page showing picks it up. */
const HANDOVER_EVENT = 'mitfah-owner-tx-handover'

/** One stored transaction per account and network, so a stuck one never blocks another network. */
const pendingKey = (userId: number | null, chainId: number) => `mitfah-pending-owner-tx:${userId ?? 'anon'}:${chainId}`

/**
 * Asks the API once whether the transaction has mined, through the endpoint that finishes it. A
 * device's passkey comes back with the wallet's keys as they are now.
 */
async function confirmOnce(pending: PendingOwnerTx): Promise<{
  mined: boolean
  seen?: boolean
  session?: SessionBlock
  recurring?: RecurringPayments
  agents?: Agents
  guard?: GuardState
}> {
  const body = { chain_id: pending.chainId, tx_hash: pending.txHash }
  const signal = timeoutSignal(REQUEST_TIMEOUT_MS)
  if (pending.confirmWith === 'guard') {
    const answer = await confirmGuardTx(body, signal)
    return answer.status === 'pending' ? { mined: false, seen: answer.seen } : { mined: true, guard: answer.state ?? undefined }
  }
  if (pending.confirmWith === 'recurring') {
    const answer = await confirmRecurringTx(body, signal)
    return answer.status === 'pending' ? { mined: false, seen: answer.seen } : { mined: true, recurring: answer.recurring }
  }
  if (pending.confirmWith === 'agents') {
    const answer = await confirmAgentTx(pending.name ? { ...body, name: pending.name } : body, signal)
    return answer.status === 'pending' ? { mined: false, seen: answer.seen } : { mined: true, agents: answer.agents }
  }
  if (pending.confirmWith === 'contacts') {
    const answer = await confirmVoidContactsTx(body, signal)
    return answer.status === 'pending' ? { mined: false, seen: answer.seen } : { mined: true }
  }
  if (pending.confirmWith !== 'session') {
    const answer = await confirmOwnerTx(body, signal)
    return answer.status === 'pending' ? { mined: false, seen: answer.seen } : { mined: true }
  }
  const answer = await confirmSessionTx(body, signal)
  return answer.status === 'pending' ? { mined: false, seen: answer.seen } : { mined: true, session: answer.session }
}

function readPending(storageKey: string): PendingOwnerTx | null {
  try {
    const raw = sessionStorage.getItem(storageKey)
    if (!raw) return null
    const pending = JSON.parse(raw) as PendingOwnerTx
    // Stored before sentAt existed: count from now.
    return { ...pending, sentAt: pending.sentAt ?? Date.now() }
  } catch {
    return null
  }
}

function writePending(storageKey: string, pending: PendingOwnerTx | null) {
  try {
    if (pending) sessionStorage.setItem(storageKey, JSON.stringify(pending))
    else sessionStorage.removeItem(storageKey)
  } catch {
    // Storage blocked: a reload mid-transaction will not resume; the transaction is unaffected.
  }
}

/** Whether a page opening now should wait for this stored transaction by itself. */
function resumable(pending: PendingOwnerTx | null): pending is PendingOwnerTx {
  return pending !== null && !pending.lost && Date.now() < pending.sentAt + GIVE_UP_MS
}

/**
 * Makes a change only the wallet's owner can sign. The API builds and test-runs the transaction,
 * the user's browser wallet signs and sends it, and the API confirms it once mined (answering
 * "pending" until then). One transaction at a time per page, which shows one network.
 *
 * The hash is kept in sessionStorage, per network, as soon as the wallet returns it, so a reload —
 * or a phone switching to the wallet app and back — keeps waiting for the same transaction.
 *
 * Every wait has an end the user can see. Before the wallet answers, "Stop waiting" (or closing the
 * dialog) gives up on it; should the wallet send after all, the hash is still picked up. After it
 * answers, the waiting stops when the network has never seen the hash for UNSEEN_GRACE_MS (a wallet
 * that failed to broadcast, or sent through another RPC), and at GIVE_UP_MS from sending.
 *
 * @param chainId  The network the wallet being changed lives on.
 * @param owner    The wallet's owner: the only address that can sign these.
 */
export function useOwnerAction(chainId: number, owner: string) {
  const { userId } = useAuth()
  const storageKey = pendingKey(userId, chainId)
  const { address, chainId: connectedChainId } = useConnection()
  const { mutateAsync: sendTransactionAsync } = useSendTransaction()
  const { mutateAsync: switchChainAsync } = useSwitchChain()
  const queryClient = useQueryClient()
  const toaster = useToaster()
  const [state, setState] = useState<OwnerTxState>(() => {
    const pending = readPending(storageKey)
    return resumable(pending)
      ? { phase: 'confirming', key: pending.key, chainId: pending.chainId, txHash: pending.txHash }
      : { phase: 'idle' }
  })
  // Bumped on every mount and unmount; a polling loop that sees it move stops quietly, so
  // StrictMode's double mount (or leaving the page) never leaves two loops reporting.
  const generation = useRef(0)
  // Bumped when the user stops waiting; an attempt that sees it move drops what it was waiting for.
  const attempt = useRef(0)
  const busy = BUSY.includes(state.phase)

  const fail = (error: unknown, key: string, pending?: PendingOwnerTx, hold?: OwnerTxSubmission['hold']) => {
    // Not sent, from a hold: the hold comes back, with what went wrong, so another way can be tried.
    if (hold) {
      setState(
        isUserRejection(error)
          ? { phase: 'held', key, chainId, ...hold, declined: true }
          : { phase: 'held', key, chainId, ...hold, error: errorText(error) },
      )
    } else if (isUserRejection(error)) setState({ phase: 'cancelled', key, chainId })
    else
      setState({
        phase: 'error',
        key,
        chainId: pending?.chainId ?? chainId,
        error: errorText(error),
        txHash: pending?.txHash,
        canResume: pending !== undefined && readPending(storageKey) !== null,
      })
  }

  /** Asks the API until the transaction has mined. Never sets state; `settle` applies the outcome. */
  const poll = async (pending: PendingOwnerTx, deadline: number): Promise<PollOutcome> => {
    const mine = generation.current
    const stale = () => generation.current !== mine
    try {
      for (;;) {
        const { mined, seen, session, recurring, agents, guard } = await confirmOnce(pending)
        if (stale()) return { kind: 'stale' }
        if (mined) {
          writePending(storageKey, null)
          // The devices show their change at once; the rest of the wallet is read again below.
          if (session) {
            queryClient.setQueryData<WalletState | null>(['wallet', pending.chainId], old => old && { ...old, session })
          }
          // So do the recurring payments and the agents, as the confirm read them back from the chain.
          if (recurring) queryClient.setQueryData(['recurring', pending.chainId], recurring)
          if (agents) queryClient.setQueryData(['agents', pending.chainId], agents)
          if (guard) queryClient.setQueryData(['guard', pending.chainId], guard)
          // Any owner change may have used a waiting one, or been approved: the protection is read again.
          else void queryClient.invalidateQueries({ queryKey: ['guard', pending.chainId] })
          await queryClient.invalidateQueries({ queryKey: ['wallet', pending.chainId] })
          return { kind: 'confirmed' }
        }
        if (seen === false && Date.now() - pending.sentAt > UNSEEN_GRACE_MS) {
          writePending(storageKey, { ...pending, lost: true })
          // A wallet that sped it up sent it again under a hash the page never learns, and that one
          // may have gone through: read the wallet again so the page shows what is true now.
          void queryClient.invalidateQueries({ queryKey: ['wallet', pending.chainId] })
          throw new Error(
            `${chainName(pending.chainId)} hasn't received this transaction. If your wallet says it failed, nothing changed and you can try again.`,
          )
        }
        if (Date.now() > deadline) {
          throw new Error('Still waiting for the network. Check your wallet for the transaction, then check again.')
        }
        await sleep(POLL_GAP_MS)
        if (stale()) return { kind: 'stale' }
      }
    } catch (error) {
      if (stale()) return { kind: 'stale' }
      // A 400 is final (it reverted, or wasn't sent to this wallet); anything else may be a blip.
      if (error instanceof ApiError && error.status === 400) writePending(storageKey, null)
      return { kind: 'failed', error }
    }
  }

  const settle = (outcome: PollOutcome, pending: PendingOwnerTx) => {
    if (outcome.kind === 'confirmed') {
      setState({ phase: 'done', key: pending.key, chainId: pending.chainId, txHash: pending.txHash })
      toaster.push(
        <Message type="success" showIcon closable>
          {pending.success}
        </Message>,
        { placement: 'topCenter', duration: 4000 },
      )
    } else if (outcome.kind === 'failed') {
      fail(outcome.error, pending.key, pending)
    }
  }

  /** "Check again" after waiting gave up or the connection dropped; also picks up a handed-over hash. */
  const resume = () => {
    const pending = readPending(storageKey)
    if (!pending) return
    setState({ phase: 'confirming', key: pending.key, chainId: pending.chainId, txHash: pending.txHash })
    const deadline = Math.max(pending.sentAt + GIVE_UP_MS, Date.now() + RECHECK_MS)
    void poll(pending, deadline).then(outcome => settle(outcome, pending))
  }

  const onMount = useEffectEvent(() => {
    const pending = readPending(storageKey)
    if (resumable(pending)) void poll(pending, pending.sentAt + GIVE_UP_MS).then(outcome => settle(outcome, pending))
    // Lost or long gone: nothing on a fresh page could offer "Check again" for it.
    else if (pending) writePending(storageKey, null)
  })
  useEffect(() => {
    generation.current += 1
    onMount()
    return () => {
      generation.current += 1
    }
  }, [])

  const onHandover = useEffectEvent(() => {
    if (!busy) resume()
  })
  useEffect(() => {
    const listener = () => onHandover()
    window.addEventListener(HANDOVER_EVENT, listener)
    return () => window.removeEventListener(HANDOVER_EVENT, listener)
  }, [])

  /**
   * Whether the owner can sign here; if not, `key`'s control says why (a hold stays, with the reason
   * under it).
   */
  const ready = (key: string, hold?: OwnerTxSubmission['hold']) => {
    let error: string | null = null
    if (!isSupportedChainId(chainId)) error = 'This network is not supported.'
    else if (!address || address.toLowerCase() !== owner.toLowerCase()) error = "Connect your wallet's owner address first."
    if (error === null) return true
    setState(hold ? { phase: 'held', key, chainId, ...hold, error } : { phase: 'error', key, chainId, error })
    return false
  }

  /** A new attempt: `abandoned` turns true once the user stops waiting on it. */
  const begin = () => {
    attempt.current += 1
    const thisAttempt = attempt.current
    return { mine: generation.current, abandoned: () => attempt.current !== thisAttempt }
  }

  /** What every owner transaction does once built: the right network, the wallet's send, the wait. */
  const sendAndConfirm = async (
    { key, tx, success, confirmWith, name, hold }: OwnerTxSubmission,
    { mine, abandoned }: ReturnType<typeof begin>,
  ): Promise<boolean> => {
    let pending: PendingOwnerTx
    // Checked by `ready` already; said again so the type knows it.
    if (!isSupportedChainId(chainId)) return false
    try {
      if (connectedChainId !== chainId) {
        setState({ phase: 'switching', key, chainId })
        await switchChainAsync({ chainId })
        if (abandoned()) return false
      }
      setState({ phase: 'signing', key, chainId })
      const txHash = await sendTransactionAsync({ ...toTxRequest(tx), chainId })
      pending = { chainId, txHash, key, success, sentAt: Date.now() }
      if (confirmWith) pending.confirmWith = confirmWith
      if (name) pending.name = name
    } catch (error) {
      // Given up on already, so whatever the wallet says now is no longer news.
      if (!abandoned()) fail(error, key, undefined, hold)
      return false
    }
    writePending(storageKey, pending)
    // The page was left, or the user stopped waiting, and the wallet sent it anyway. Rather than
    // poll from a page nobody sees, hand the stored hash to the page showing now (this one, after a
    // "Stop waiting"); one that mounts later finds it in storage.
    if (generation.current !== mine || abandoned()) {
      window.dispatchEvent(new Event(HANDOVER_EVENT))
      return false
    }
    setState({ phase: 'confirming', key, chainId, txHash: pending.txHash })
    const outcome = await poll(pending, pending.sentAt + GIVE_UP_MS)
    settle(outcome, pending)
    return outcome.kind === 'confirmed'
  }

  /**
   * Makes the change. Resolves true once the network has confirmed it. A change theft protection
   * holds back ends in `held` instead, with nothing sent.
   */
  const run = async (request: OwnerTxRequest): Promise<boolean> => {
    const { key, action, success } = request
    if (busy || !ready(key)) return false
    const thisAttempt = begin()
    let prepared: PreparedOwnerTx
    try {
      // Prepared first: a change that would fail is refused before the wallet is bothered at all.
      setState({ phase: 'preparing', key, chainId })
      prepared = await prepareOwnerAction(chainId, action, timeoutSignal(REQUEST_TIMEOUT_MS))
    } catch (error) {
      if (!thisAttempt.abandoned()) fail(error, key)
      return false
    }
    if (thisAttempt.abandoned()) return false
    if (prepared.tx === null) {
      setState({ phase: 'held', key, chainId, guard: prepared.guard, request })
      return false
    }
    return sendAndConfirm(
      { key, tx: prepared.tx, success, confirmWith: confirmWithFor(action), name: addedAgentName(action) },
      thisAttempt,
    )
  }

  /**
   * Shows `guard` on `request`'s control as if its prepare had answered with it: how a waiting change's
   * "Approve now" reuses the hold's way forward.
   */
  const hold = (request: OwnerTxRequest, guard: GuardBlock) => {
    if (busy) return
    attempt.current += 1
    setState({ phase: 'held', key: request.key, chainId, guard, request })
  }

  /** Sends a transaction built elsewhere from the owner's wallet. Resolves true once confirmed. */
  const submit = async (submission: OwnerTxSubmission): Promise<boolean> => {
    if (busy || !ready(submission.key, submission.hold)) return false
    return sendAndConfirm(submission, begin())
  }

  /** "Stop waiting": gives up on the API or the wallet before any transaction exists. */
  const abandon = () => {
    if (!BEFORE_SEND.includes(state.phase)) return
    attempt.current += 1
    setState({ phase: 'abandoned', key: state.key, chainId })
  }

  /**
   * For a dialog closing, so it opens clean next time: forgets how its own control's last attempt
   * ended, and stops waiting on the wallet. A transaction already sent keeps being confirmed.
   */
  const release = (key: string) => {
    if (state.key !== key || state.phase === 'confirming') return
    if (BEFORE_SEND.includes(state.phase)) attempt.current += 1
    setState({ phase: 'idle' })
  }

  return { state, busy, run, submit, hold, resume, abandon, release, chainId, owner }
}

export type OwnerActionHandle = ReturnType<typeof useOwnerAction>

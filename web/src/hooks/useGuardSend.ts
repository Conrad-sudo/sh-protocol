import { useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { useConnection, useSendTransaction, useSwitchChain } from 'wagmi'
import { confirmGuardTx } from '../api/guard'
import type { GuardConfirmResult, PreparedTx } from '../api/types'
import {
  GIVE_UP_MS,
  POLL_GAP_MS,
  REQUEST_TIMEOUT_MS,
  sleep,
  timeoutSignal,
  toTxRequest,
  UNSEEN_GRACE_MS,
} from '../lib/tx'
import { chainName, isSupportedChainId } from '../wallet/chains'
import { guardKey } from './useGuard'
import { TRANSACTIONS_KEY } from './useTransactions'

export type Confirmed = Extract<GuardConfirmResult, { status: 'confirmed' }>

/** A guard transaction sent but not landed yet, kept so a page can say which. */
export class GuardTxError extends Error {
  readonly txHash?: string

  constructor(message: string, txHash?: string) {
    super(message)
    this.name = 'GuardTxError'
    this.txHash = txHash
  }
}

/** Asks Mitfah until the guard transaction `txHash` has landed and is recorded. */
async function follow(chainId: number, txHash: string): Promise<Confirmed> {
  const sentAt = Date.now()
  for (;;) {
    const answer = await confirmGuardTx({ chain_id: chainId, tx_hash: txHash }, timeoutSignal(REQUEST_TIMEOUT_MS))
    if (answer.status === 'confirmed') return answer
    if (answer.seen === false && Date.now() - sentAt > UNSEEN_GRACE_MS) {
      throw new GuardTxError(
        `${chainName(chainId)} hasn't received this transaction. If your wallet says it failed, nothing changed and you can try again.`,
        txHash,
      )
    }
    if (Date.now() - sentAt > GIVE_UP_MS) {
      throw new GuardTxError('Still waiting for the network. Theft protection below shows it once it lands.', txHash)
    }
    await sleep(POLL_GAP_MS)
  }
}

/** Where a second key's send is: signing (the passkey, or the server building it), the wallet, the network. */
export type GuardSendPhase = 'idle' | 'building' | 'sending' | 'confirming'

/**
 * Sends a guard transaction from whichever wallet the browser has connected -- a second key's cancel
 * or freeze, the guardian's own, a recovery -- and follows it until Mitfah has recorded it. That
 * wallet pays the network fee: Mitfah sends nothing.
 *
 * `send` takes the transaction as a promise, so a passkey's prompt can open inside the tap first and
 * the transaction be built from its answer.
 */
export function useGuardSend(chainId: number) {
  const { chainId: connectedChainId } = useConnection()
  const { mutateAsync: switchChainAsync } = useSwitchChain()
  const { mutateAsync: sendTransactionAsync } = useSendTransaction()
  const queryClient = useQueryClient()
  const [phase, setPhase] = useState<GuardSendPhase>('idle')
  const [txHash, setTxHash] = useState<string | null>(null)

  const mutation = useMutation({
    // A passkey's prompt may already be open: its answer must reach the server whatever the browser
    // thinks of its connection.
    networkMode: 'always',
    mutationFn: async (build: Promise<PreparedTx>): Promise<Confirmed> => {
      setTxHash(null)
      setPhase('building')
      const tx = await build
      if (!isSupportedChainId(chainId)) throw new Error('This network is not supported.')
      setPhase('sending')
      if (connectedChainId !== chainId) await switchChainAsync({ chainId })
      const hash = await sendTransactionAsync({ ...toTxRequest(tx), chainId })
      setTxHash(hash)
      setPhase('confirming')
      return follow(chainId, hash)
    },
    onSettled: () => {
      setPhase('idle')
      void queryClient.invalidateQueries({ queryKey: guardKey(chainId) })
      void queryClient.invalidateQueries({ queryKey: ['wallet', chainId] })
      void queryClient.invalidateQueries({ queryKey: TRANSACTIONS_KEY })
    },
  })

  return { ...mutation, phase, txHash }
}

export type GuardSendHandle = ReturnType<typeof useGuardSend>

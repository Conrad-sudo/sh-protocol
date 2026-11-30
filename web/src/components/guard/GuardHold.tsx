import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { useConnection, useSignTypedData, useSwitchChain } from 'wagmi'
import { Button, Loader, Message, Text } from 'rsuite'
import { attachApproval } from '../../api/guard'
import type { GuardBlock, GuardReason, SecondKeyAnswer, SignOptions } from '../../api/types'
import { freshSignOptions, useSignOptions } from '../../hooks/useGuard'
import type { OwnerActionHandle, OwnerTxRequest } from '../../hooks/useOwnerAction'
import {
  addedAgentName,
  checkApprovedTx,
  checkSignOptions,
  confirmWithFor,
  formatWait,
  rememberQueuedName,
  same,
  typedDataDefinition,
} from '../../lib/guard'
import { isPasskeyError, signWithPasskey } from '../../lib/passkey'
import { errorText, isUserRejection } from '../../lib/tx'
import { isSupportedChainId } from '../../wallet/chains'
import { AddressText } from '../AddressText'

/** Held back for a reason a second key's approval answers: it then runs at once. */
const APPROVABLE: GuardReason[] = [
  'must_wait',
  'waiting',
  'expired',
  'frozen',
  'needs_approval',
  'no_turn_off_request',
  'turn_off_not_ready',
  'turn_off_expired',
]
/** Turning protection off without a request yet: asking for it is the way on the owner key alone. */
const REQUESTABLE: GuardReason[] = ['no_turn_off_request', 'turn_off_expired']

/**
 * A change theft protection held back (useOwnerAction's `held`), shown under its control, with the
 * ways forward: queue it to run once the wait is over, or run it now with a second key's approval --
 * a passkey this wallet trusts, or the guardian's wallet.
 */
export function GuardHold({ tx }: { tx: OwnerActionHandle }) {
  const { guard: block, request, error, declined } = tx.state
  if (!block || !request) return null
  // A new hold starts clean: no step or problem of an earlier one carries over.
  return (
    <Hold key={`${request.key}:${block.data}`} tx={tx} block={block} request={request} error={error} declined={declined} />
  )
}

function Hold({
  tx,
  block,
  request,
  error,
  declined,
}: {
  tx: OwnerActionHandle
  block: GuardBlock
  request: OwnerTxRequest
  error?: string
  declined?: boolean
}) {
  const { chainId, owner } = tx
  const { address, chainId: connectedChainId } = useConnection()
  const { mutateAsync: switchChainAsync } = useSwitchChain()
  const { mutateAsync: signTypedDataAsync } = useSignTypedData()
  const approvable = APPROVABLE.includes(block.reason)
  const options = useSignOptions(chainId, approvable ? { purpose: 'approve', target: block.target, data: block.data } : null)
  const guardian = block.protection.guardian
  // Approving as the guardian from this browser: the wallet switches to the guardian to sign, then
  // back to the owner to send.
  const [guardianStep, setGuardianStep] = useState<'off' | 'sign' | 'send'>('off')
  const [guardianSignature, setGuardianSignature] = useState<{ deadline: number; signature: string } | null>(null)
  const [signing, setSigning] = useState(false)
  const [problem, setProblem] = useState<string | null>(null)
  const hold = { guard: block, request }

  const approve = useMutation({
    // The passkey prompt is already open, so its answer must reach the server whatever the browser
    // thinks of its connection.
    networkMode: 'always',
    mutationFn: async ({ deadline, answer }: { deadline: number; answer: Promise<SecondKeyAnswer> }) => {
      const attached = await attachApproval(chainId, { target: block.target, data: block.data }, deadline, await answer)
      checkApprovedTx(attached.tx, block.target, block.data)
      return attached
    },
    onSuccess: attached => {
      void tx.submit({
        key: request.key,
        tx: attached.tx,
        success: request.success,
        confirmWith: confirmWithFor(request.action),
        name: addedAgentName(request.action),
        hold,
      })
    },
  })

  /** The sign options, checked against this change; null (and why) when they can't be used yet. */
  const checked = (): SignOptions | null => {
    setProblem(null)
    approve.reset()
    const fresh = freshSignOptions(options)
    if (!fresh) {
      setProblem('Getting the approval ready. Try again in a moment.')
      return null
    }
    try {
      checkSignOptions(
        fresh,
        { purpose: 'approve', account: block.account, target: block.target, data: block.data },
        chainId,
        block.guard,
      )
    } catch (e) {
      setProblem(errorText(e))
      return null
    }
    return fresh
  }

  // From the tap: the prompt opens inside it, before anything is awaited.
  const withPasskey = () => {
    const fresh = checked()
    if (!fresh?.passkey) return
    approve.mutate({ deadline: fresh.deadline, answer: signWithPasskey(fresh.passkey).then(credential => ({ credential })) })
  }

  const signAsGuardian = async () => {
    const fresh = checked()
    if (!fresh) return
    setSigning(true)
    try {
      // A wallet signs typed data only for the network it is on.
      if (connectedChainId !== chainId && isSupportedChainId(chainId)) await switchChainAsync({ chainId })
      const signature = await signTypedDataAsync(typedDataDefinition(fresh.typed_data))
      setGuardianSignature({ deadline: fresh.deadline, signature })
      setGuardianStep('send')
    } catch (e) {
      setProblem(isUserRejection(e) ? 'Cancelled. Your guardian signed nothing.' : errorText(e))
    } finally {
      setSigning(false)
    }
  }

  const sendGuardianApproval = () => {
    if (!guardianSignature) return
    setProblem(null)
    approve.mutate({
      deadline: guardianSignature.deadline,
      answer: Promise.resolve({ signature: guardianSignature.signature }),
    })
  }

  const queue = () => {
    if (!block.queue_tx) return
    const name = addedAgentName(request.action)
    if (name && block.entry_id) rememberQueuedName(block.entry_id, name)
    void tx.submit({
      key: request.key,
      tx: block.queue_tx,
      confirmWith: 'guard',
      success: `Queued. It can run in ${formatWait(block.wait_secs)}: find it under Theft protection in Controls.`,
      hold,
    })
  }

  const requestTurnOff = () =>
    void tx.run({
      key: request.key,
      action: { kind: 'guard', action: 'request_turn_off' },
      success: 'Asked to turn theft protection off. In 30 days your owner key alone can turn it off.',
    })

  const passkeyReady = approvable && options.data?.passkey
  const sending = approve.isPending || approve.isSuccess
  const approveError = approve.error
  const info = block.reason === 'already_queued' || block.reason === 'turn_off_already_requested'

  return (
    <div className="mf-guard-hold">
      <Message type={info ? 'info' : 'warning'} showIcon className="mf-tx-status">
        {block.message}
      </Message>
      {guardianStep === 'sign' && guardian && (
        <Text className="mf-settings-note">
          Switch your wallet to your guardian, <AddressText address={guardian} />, then sign. It sends nothing and pays
          nothing.
        </Text>
      )}
      {guardianStep === 'send' && (
        <Text className="mf-settings-note">
          Your guardian signed. Switch back to your owner address, <AddressText address={owner} />, to send the change.
        </Text>
      )}
      {declined && !problem && !approveError && (
        <Message type="info" showIcon className="mf-tx-status">
          Cancelled — nothing was sent.
        </Message>
      )}
      {(error || problem || approveError) && (
        <Message
          type={approveError && isPasskeyError(approveError, 'cancelled') ? 'info' : 'error'}
          showIcon
          className="mf-tx-status"
        >
          {approveError ? (isPasskeyError(approveError) ? approveError.message : errorText(approveError)) : (problem ?? error)}
        </Message>
      )}
      <div className="mf-guard-actions">
        {guardianStep === 'off' && (
          <>
            {block.queue_tx && (
              <Button appearance="primary" disabled={sending} onClick={queue}>
                Queue it
              </Button>
            )}
            {REQUESTABLE.includes(block.reason) && (
              <Button appearance="primary" disabled={sending} onClick={requestTurnOff}>
                Ask to turn it off
              </Button>
            )}
            {passkeyReady && (
              <Button loading={sending} onClick={withPasskey}>
                Approve with a passkey
              </Button>
            )}
            {approvable && guardian && (
              <Button disabled={sending} onClick={() => setGuardianStep('sign')}>
                Approve with your guardian
              </Button>
            )}
          </>
        )}
        {guardianStep === 'sign' && (
          <Button
            appearance="primary"
            loading={signing}
            disabled={!same(address, guardian) || options.isPending}
            onClick={() => void signAsGuardian()}
          >
            Sign as guardian
          </Button>
        )}
        {guardianStep === 'send' && (
          <Button appearance="primary" loading={sending} disabled={!same(address, owner)} onClick={sendGuardianApproval}>
            Send the change
          </Button>
        )}
        {guardianStep !== 'off' && (
          <Button
            appearance="link"
            disabled={sending}
            onClick={() => {
              setGuardianStep('off')
              setGuardianSignature(null)
              setProblem(null)
            }}
          >
            Back
          </Button>
        )}
        <Button appearance="link" disabled={sending} onClick={() => tx.release(request.key)}>
          Not now
        </Button>
      </div>
      {approvable && options.isPending && <Loader size="xs" content="Getting the approval ready…" />}
      {approvable && options.isError && (
        <Text size="sm" muted>
          A second key's approval can't be offered right now: {errorText(options.error)}
        </Text>
      )}
    </div>
  )
}

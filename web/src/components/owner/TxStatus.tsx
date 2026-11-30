import { Button, Loader, Message } from 'rsuite'
import type { OwnerActionHandle } from '../../hooks/useOwnerAction'
import { chainName, explorerUrl } from '../../wallet/chains'
import { GuardHold } from '../guard/GuardHold'

interface TxStatusProps {
  tx: OwnerActionHandle
  /** Only the control that started the transaction shows its progress. */
  txKey: string
  /** What to say once it's confirmed. Left out, success is only announced by the toast. */
  doneText?: string
}

/**
 * How an owner transaction is going, and what to do if it stopped -- or, held back by theft
 * protection, the ways forward.
 */
export function TxStatus({ tx, txKey, doneText }: TxStatusProps) {
  const { state } = tx
  if (state.key !== txKey) return null

  const link = state.txHash && state.chainId ? explorerUrl(state.chainId, 'tx', state.txHash) : null
  const viewTx = link && (
    <>
      {' '}
      <a href={link} target="_blank" rel="noreferrer">
        View the transaction
      </a>
    </>
  )
  // Nothing has been sent yet, so giving up is always safe: the page picks it up if the wallet sends later.
  const waiting = (text: string) => (
    <div className="mf-tx-status">
      <Loader content={text} />{' '}
      <Button appearance="link" size="sm" onClick={tx.abandon}>
        Stop waiting
      </Button>
    </div>
  )

  // The Loader is already a status region; wrapping it in another makes screen readers repeat it.
  switch (state.phase) {
    case 'preparing':
      return waiting('Checking the change…')
    case 'switching':
      return waiting(`Switch your wallet to ${chainName(state.chainId)}.`)
    case 'signing':
      return waiting('Confirm in your wallet.')
    case 'confirming':
      return (
        <div className="mf-tx-status">
          <Loader content={`Waiting for ${chainName(state.chainId)} to confirm…`} />
          {viewTx}
        </div>
      )
    case 'done':
      return doneText ? (
        <Message type="success" showIcon className="mf-tx-status">
          {doneText}
          {viewTx}
        </Message>
      ) : null
    case 'cancelled':
      return (
        <Message type="info" showIcon className="mf-tx-status">
          Cancelled — nothing was sent.
        </Message>
      )
    case 'abandoned':
      return (
        <Message type="info" showIcon className="mf-tx-status">
          Stopped waiting. If your wallet still shows the request, reject it there.
        </Message>
      )
    case 'held':
      return <GuardHold tx={tx} />
    case 'error':
      return (
        <Message type="error" showIcon className="mf-tx-status">
          {state.error}
          {viewTx}
          {state.canResume && (
            <>
              {' '}
              <Button appearance="link" size="sm" onClick={tx.resume}>
                Check again
              </Button>
            </>
          )}
        </Message>
      )
    default:
      return null
  }
}

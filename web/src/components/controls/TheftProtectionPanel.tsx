import { useState } from 'react'
import { getAddress } from 'viem'
import { Button, Form, Input, Placeholder, SegmentedControl, Text } from 'rsuite'
import type { Chain, GuardBlock, GuardEntry, GuardState, Protection } from '../../api/types'
import { useGuard } from '../../hooks/useGuard'
import { useNow } from '../../hooks/useNow'
import { describedBy } from '../../lib/fields'
import { formatDateTime, formatTimeLeft, shortAddress } from '../../lib/format'
import { formatShare, formatWait, guardianProblem, NO_WAIT_CHOICES, WAIT_CHOICES } from '../../lib/guard'
import { explorerUrl } from '../../wallet/chains'
import { AddressText } from '../AddressText'
import { Explained, FieldError, FieldLabel } from '../Explained'
import { GlassPanel } from '../Glass'
import { SecondKeyDialog, type SecondKeyTask } from '../guard/SecondKeyDialog'
import { TxButton } from '../owner/TxButton'
import { TxStatus } from '../owner/TxStatus'
import { QueryError } from '../QueryError'
import { StatusTag } from '../StatusTag'
import { ControlRow } from './ControlRow'
import type { ControlPanelProps } from './types'

const TITLE_ID = 'theft-protection'

/**
 * Theft protection for the owner key (OwnerGuard). With it on, an owner change that could move money
 * or loosen a limit waits, or runs at once with a second key's approval. This card shows the settings
 * (each itself held back like any owner change), what is waiting with a countdown, and the second
 * keys' own actions -- cancel, freeze, recover -- which need no owner key, so they work while the
 * owner wallet is lost or in a thief's hands.
 */
export function TheftProtectionPanel(props: ControlPanelProps & { chain: Chain | undefined }) {
  const guard = useGuard(props.wallet.chain_id)
  const header = <h2 id={TITLE_ID}>Theft protection</h2>

  let body
  if (guard.isPending) body = <Placeholder.Paragraph rows={3} active />
  else if (guard.isError) {
    body = <QueryError what="theft protection" error={guard.error} onRetry={() => void guard.refetch()} />
  } else if (!guard.data?.available) {
    body = (
      <ControlRow
        title="Protection"
        status={<StatusTag tone="neutral">Off</StatusTag>}
        help="This wallet was made before theft protection, so its owner key always acts at once."
      />
    )
  } else if (!guard.data.protection.on) {
    body = (
      <>
        <ControlRow
          title="Protection"
          status={<StatusTag tone="neutral">Off</StatusTag>}
          help="Your owner key acts at once. Theft protection is chosen when a wallet is created."
        />
        <Activity state={guard.data} chainId={props.wallet.chain_id} />
      </>
    )
  } else {
    body = <ProtectionOn {...props} state={guard.data} protection={guard.data.protection} />
  }

  return (
    <GlassPanel bordered header={header} className="mf-card">
      {body}
    </GlassPanel>
  )
}

function ProtectionOn({
  wallet,
  tx,
  locked,
  start,
  ask,
  chain,
  state,
  protection,
}: ControlPanelProps & { chain: Chain | undefined; state: GuardState; protection: Protection }) {
  const now = useNow(30_000)
  const [task, setTask] = useState<SecondKeyTask | null>(null)
  const [taskOpen, setTaskOpen] = useState(false)
  const guard = state.guard!
  const open = (next: SecondKeyTask) => {
    setTask(next)
    setTaskOpen(true)
  }
  const turnOffAt = state.turn_off_at * 1000
  const guardianLink =
    task?.purpose === 'cancel' ? task.entry.cancel_url : task?.purpose === 'freeze' ? state.freeze_url : undefined

  return (
    <>
      <ControlRow
        title="Protection"
        status={
          protection.frozen ? <StatusTag tone="danger">Frozen</StatusTag> : <StatusTag tone="success">On</StatusTag>
        }
        help={
          protection.frozen
            ? 'Nothing leaves on your owner key alone, and every change needs a second key until you unfreeze it.'
            : `Changes that could move money or loosen a limit wait ${formatWait(protection.wait_secs)}. A passkey${protection.guardian ? ' or your guardian' : ''} can approve one to run at once, or cancel it.`
        }
        action={
          protection.frozen ? (
            <TxButton
              tx={tx}
              txKey="guard-unfreeze"
              appearance="ghost"
              color="orange"
              disabled={locked}
              onClick={() =>
                start({
                  key: 'guard-unfreeze',
                  action: { kind: 'guard', action: 'unfreeze' },
                  success: 'Unfrozen. Changes wait again, and the no-wait share is back.',
                })
              }
            >
              Unfreeze
            </TxButton>
          ) : (
            <Button appearance="ghost" color="red" onClick={() => open({ purpose: 'freeze' })}>
              Freeze wallet
            </Button>
          )
        }
      >
        <TxStatus tx={tx} txKey="guard-unfreeze" />
      </ControlRow>

      <Waiting
        state={state}
        protection={protection}
        wallet={wallet}
        tx={tx}
        locked={locked}
        start={start}
        ask={ask}
        now={now}
        onCancel={entry => open({ purpose: 'cancel', entry })}
      />

      <WaitEditor key={`wait:${protection.wait_secs}`} {...{ wallet, tx, locked, start, ask }} protection={protection} />
      <NoWaitEditor key={`share:${protection.no_wait_bps}`} {...{ wallet, tx, locked, start, ask }} protection={protection} />
      <GuardianEditor
        key={`guardian:${protection.guardian ?? ''}`}
        {...{ wallet, tx, locked, start, ask }}
        protection={protection}
      />

      <ControlRow
        title="Recover"
        help={
          protection.guardian
            ? 'Lost your owner key, or someone else has it? A passkey and your guardian together hand the wallet to a new owner address.'
            : 'Needs a guardian: with one, a passkey and your guardian together can hand the wallet to a new owner address.'
        }
        action={
          <Button appearance="ghost" disabled={!protection.guardian} onClick={() => open({ purpose: 'recover' })}>
            Recover wallet
          </Button>
        }
      />

      <ControlRow
        title="Turn off"
        status={state.turn_off_at > 0 ? <StatusTag tone="warning">Requested</StatusTag> : undefined}
        help={
          state.turn_off_at > 0
            ? `Your owner key alone can turn it off from ${formatDateTime(turnOffAt)}${now < turnOffAt ? ` (in ${formatTimeLeft(turnOffAt - now)})` : ''}. Didn't ask for this? Call it off with your owner key and a second key, or recover the wallet.`
            : "On your owner key alone it takes 30 days from asking; with a second key's approval, it happens at once."
        }
        action={
          <div className="mf-control-buttons">
            {state.turn_off_at > 0 && (
              <TxButton
                tx={tx}
                txKey="guard-cancel-turn-off"
                appearance="ghost"
                disabled={locked}
                onClick={() =>
                  start({
                    key: 'guard-cancel-turn-off',
                    action: { kind: 'guard', action: 'cancel_turn_off' },
                    success: 'Called off. Theft protection stays on.',
                  })
                }
              >
                Call it off
              </TxButton>
            )}
            <TxButton
              tx={tx}
              txKey="guard-turn-off"
              appearance="ghost"
              color="orange"
              disabled={locked}
              onClick={() =>
                ask({
                  title: 'Turn off theft protection?',
                  body: (
                    <Text>
                      Your owner key will act at once again: anyone who steals it can empty the wallet straight away. It
                      can't be turned back on.
                    </Text>
                  ),
                  confirmLabel: 'Turn it off',
                  request: {
                    key: 'guard-turn-off',
                    action: { kind: 'guard', action: 'turn_off' },
                    success: 'Theft protection is off. Your owner key acts at once.',
                  },
                })
              }
            >
              Turn off
            </TxButton>
          </div>
        }
      >
        <TxStatus tx={tx} txKey="guard-cancel-turn-off" />
        <TxStatus tx={tx} txKey="guard-turn-off" />
      </ControlRow>

      <Activity state={state} chainId={wallet.chain_id} />

      <SecondKeyDialog
        open={taskOpen}
        onClose={() => setTaskOpen(false)}
        chainId={wallet.chain_id}
        account={wallet.address}
        guard={guard}
        protection={protection}
        task={task}
        nativeTicker={chain?.native_ticker ?? 'ETH'}
        guardianLink={guardianLink}
      />
    </>
  )
}

/** The changes waiting on the guard, each with when it can run, and what can be done about it. */
function Waiting({
  state,
  protection,
  wallet,
  tx,
  locked,
  start,
  now,
  onCancel,
}: ControlPanelProps & {
  state: GuardState
  protection: Protection
  now: number
  onCancel: (entry: GuardEntry) => void
}) {
  const entries = state.entries.filter(entry => now <= entry.expires_at * 1000)
  return (
    <div className="mf-control-row">
      <Explained level={3} title="Waiting changes">
        {entries.length === 0
          ? 'Nothing is waiting.'
          : "Each runs only once its wait is over, from here. Cancel anything you didn't ask for: someone may have your owner key."}
      </Explained>
      {entries.length > 0 && (
        <ul className="mf-device-list mf-guard-entries">
          {entries.map(entry => {
            const key = `guard-run:${entry.id}`
            const ready = now >= entry.ready_at * 1000
            const request = {
              key,
              action: {
                kind: 'guard',
                action: 'run',
                target: entry.target,
                data: entry.data,
                runsOn: entry.runs_on,
                entryId: entry.id,
              },
              success: `Done: ${entry.description}.`,
            } as const
            // "Run now": the change's own call, with a second key's approval, as a hold offers it.
            const block: GuardBlock = {
              reason: 'waiting',
              message: `This can run from ${formatDateTime(entry.ready_at * 1000)}. Run it now with a passkey's${protection.guardian ? " or your guardian's" : ''} approval.`,
              account: wallet.address,
              guard: state.guard,
              target: entry.target,
              data: entry.data,
              entry_id: entry.id,
              wait_secs: protection.wait_secs,
              ready_at: entry.ready_at,
              ready_for_secs: state.limits.ready_for_secs,
              queue_tx: null,
              protection,
            }
            return (
              <li key={entry.id}>
                <ControlRow
                  title={entry.description}
                  status={
                    ready ? <StatusTag tone="warning">Ready</StatusTag> : <StatusTag tone="neutral">Waiting</StatusTag>
                  }
                  help={
                    ready
                      ? `Run it by ${formatDateTime(entry.expires_at * 1000)}, or it expires.`
                      : `Can run in ${formatTimeLeft(entry.ready_at * 1000 - now)}, from ${formatDateTime(entry.ready_at * 1000)}.`
                  }
                  action={
                    <div className="mf-control-buttons">
                      {ready ? (
                        <TxButton tx={tx} txKey={key} appearance="primary" disabled={locked} onClick={() => start(request)}>
                          Run
                        </TxButton>
                      ) : (
                        <Button appearance="ghost" disabled={locked || tx.busy} onClick={() => tx.hold(request, block)}>
                          Run now
                        </Button>
                      )}
                      <Button appearance="ghost" color="red" onClick={() => onCancel(entry)}>
                        Cancel
                      </Button>
                    </div>
                  }
                >
                  <TxStatus tx={tx} txKey={key} />
                </ControlRow>
              </li>
            )
          })}
        </ul>
      )}
    </div>
  )
}

type EditorProps = ControlPanelProps & { protection: Protection }

/** Choices with the wallet's own value among them, so the control never claims one it doesn't have. */
function withCurrent(choices: { label: string; value: number }[], current: number, label: string) {
  return choices.some(c => c.value === current)
    ? choices
    : [...choices, { label, value: current }].sort((a, b) => a.value - b.value)
}

function WaitEditor({ tx, locked, start, ask, protection }: EditorProps) {
  const current = protection.wait_secs
  const [value, setValue] = useState(current)
  const save = () => {
    const request = {
      key: 'guard-wait',
      action: { kind: 'guard', action: 'set_wait', waitSecs: value },
      success: `Changes now wait ${formatWait(value)}.`,
    } as const
    if (value < current) {
      ask({
        title: 'Shorten the wait?',
        body: (
          <Text>
            Changes will wait {formatWait(value)} instead of {formatWait(current)}: less time to cancel one you didn't ask
            for.
          </Text>
        ),
        confirmLabel: 'Shorten wait',
        request,
      })
    } else start(request)
  }
  return (
    <Form fluid className="mf-control-form" disabled={locked} onSubmit={save}>
      <Form.Group controlId="guard-wait">
        <FieldLabel help="How long an owner change waits before it can run.">Wait</FieldLabel>
        <div className="mf-inline-field">
          <SegmentedControl
            aria-label="Wait"
            data={withCurrent(WAIT_CHOICES, current, formatWait(current))}
            value={value}
            disabled={locked}
            onChange={next => setValue(Number(next))}
          />
          <TxButton tx={tx} txKey="guard-wait" type="submit" appearance="primary" disabled={locked || value === current}>
            Save
          </TxButton>
        </div>
      </Form.Group>
      <TxStatus tx={tx} txKey="guard-wait" />
    </Form>
  )
}

function NoWaitEditor({ tx, locked, start, ask, protection }: EditorProps) {
  const current = protection.no_wait_bps
  const [value, setValue] = useState(current)
  const save = () => {
    const request = {
      key: 'guard-no-wait',
      action: { kind: 'guard', action: 'set_no_wait', noWaitBps: value },
      success: value === 0 ? 'Every withdrawal now waits.' : `${formatShare(value)} of each token can now leave a day with no wait.`,
    } as const
    if (value > current) {
      ask({
        title: 'Raise the no-wait share?',
        body: (
          <Text>
            Your owner key alone will be able to take {formatShare(value)} of each token's balance a day at once, up from{' '}
            {formatShare(current)}. So could a thief with it.
          </Text>
        ),
        confirmLabel: 'Raise share',
        request,
      })
    } else start(request)
  }
  return (
    <Form fluid className="mf-control-form" disabled={locked} onSubmit={save}>
      <Form.Group controlId="guard-no-wait">
        <FieldLabel
          help={
            current === 0
              ? 'Every withdrawal waits.'
              : `Up to ${formatShare(current)} of each token's balance a day leaves at once, on your owner key alone.`
          }
        >
          No-wait withdrawals
        </FieldLabel>
        <div className="mf-inline-field">
          <SegmentedControl
            aria-label="No-wait withdrawals"
            data={withCurrent(NO_WAIT_CHOICES, current, formatShare(current))}
            value={value}
            disabled={locked}
            onChange={next => setValue(Number(next))}
          />
          <TxButton tx={tx} txKey="guard-no-wait" type="submit" appearance="primary" disabled={locked || value === current}>
            Save
          </TxButton>
        </div>
      </Form.Group>
      <TxStatus tx={tx} txKey="guard-no-wait" />
    </Form>
  )
}

function GuardianEditor({ wallet, tx, locked, start, ask, protection }: EditorProps) {
  const current = protection.guardian
  const [value, setValue] = useState(current ?? '')
  const typed = value.trim()
  const problem = typed ? guardianProblem(typed, wallet.owner, wallet.address) : null
  const changed = typed !== '' && !problem && getAddress(typed) !== current

  const save = () => {
    if (!changed) return
    const guardian = getAddress(typed)
    start({
      key: 'guard-guardian',
      action: { kind: 'guard', action: 'set_guardian', guardian },
      success: `Your guardian is now ${shortAddress(guardian)}.`,
    })
  }
  const remove = () =>
    ask({
      title: 'Remove your guardian?',
      body: (
        <Text>
          Your passkeys become the wallet's only second keys, and a lost owner key can no longer be recovered.
        </Text>
      ),
      confirmLabel: 'Remove guardian',
      request: {
        key: 'guard-guardian',
        action: { kind: 'guard', action: 'set_guardian', guardian: null },
        success: 'Your wallet has no guardian now. Your passkeys are its second keys.',
      },
    })

  return (
    <Form fluid className="mf-control-form" disabled={locked} onSubmit={save}>
      <Form.Group controlId="guard-guardian">
        <FieldLabel
          help={
            current
              ? 'A wallet you hold apart from your owner key: it can approve, cancel, freeze and, with a passkey, recover.'
              : 'None: your passkeys are the only second keys. Add a wallet you hold apart from your owner key, such as a hardware wallet.'
          }
        >
          Guardian
        </FieldLabel>
        <div className="mf-inline-field">
          <Input
            id="guard-guardian"
            value={value}
            placeholder="0x…"
            autoComplete="off"
            spellCheck={false}
            disabled={locked}
            onChange={setValue}
            aria-describedby={describedBy('guard-guardian', problem)}
            aria-invalid={!!problem}
          />
          <TxButton tx={tx} txKey="guard-guardian" type="submit" appearance="primary" disabled={locked || !changed}>
            Save
          </TxButton>
          {current && (
            <Button appearance="ghost" color="red" disabled={locked || tx.busy} onClick={remove}>
              Remove
            </Button>
          )}
        </div>
        {problem && <FieldError>{problem}</FieldError>}
        {current && (
          <Text size="sm" muted>
            Now: <AddressText address={current} />
          </Text>
        )}
      </Form.Group>
      <TxStatus tx={tx} txKey="guard-guardian" />
    </Form>
  )
}

/**
 * An event's words without the link Telegram's alert ends with: here, what it links to is on the card
 * already.
 */
function withoutLink(text: string) {
  return text.replace(/:?\s*https?:\/\/\S+$/, '.').replace(/\.\.$/, '.')
}

/** The guard's latest events on this wallet, in words. */
function Activity({ state, chainId }: { state: GuardState; chainId: number }) {
  const events = state.events.filter(event => event.text)
  if (events.length === 0) return null
  return (
    <div className="mf-control-row">
      <Explained level={3} title="Recent activity" />
      <ul className="mf-guard-events">
        {events.map(event => {
          const link = explorerUrl(chainId, 'tx', event.tx_hash)
          return (
            <li key={`${event.tx_hash}:${event.event}:${event.block}`}>
              <Text as="span">{withoutLink(event.text!)}</Text>{' '}
              {event.mined_at && (
                <Text as="span" size="sm" muted>
                  {formatDateTime(event.mined_at * 1000)}
                </Text>
              )}{' '}
              {link && (
                <a href={link} target="_blank" rel="noreferrer">
                  View
                </a>
              )}
            </li>
          )
        })}
      </ul>
    </div>
  )
}

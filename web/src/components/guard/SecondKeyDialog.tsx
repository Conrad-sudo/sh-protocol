import { useState } from 'react'
import { useMutation } from '@tanstack/react-query'
import { useNavigate } from 'react-router'
import { encodeFunctionData, getAddress, type Hex } from 'viem'
import { useConnection, useSignMessage } from 'wagmi'
import { Button, Form, Input, Loader, Message, Modal, Text, useToaster } from 'rsuite'
import { prepareRecover, prepareSigned } from '../../api/guard'
import type { GuardEntry, GuardSignRequest, Protection, RecoverTx } from '../../api/types'
import { useAuth } from '../../auth/useAuth'
import { freshSignOptions, useSignOptions } from '../../hooks/useGuard'
import { useGuardSend } from '../../hooks/useGuardSend'
import { useLayoutMode } from '../../layouts/useLayoutMode'
import { describedBy } from '../../lib/fields'
import { checkGuardTx, checkSignOptions, CONSENT_USABLE_SECS, newOwnerProblem, same, type Expected } from '../../lib/guard'
import { GUARD_ABI } from '../../lib/guardAbi'
import { isPasskeyError, signWithPasskey } from '../../lib/passkey'
import { errorText, isUserRejection } from '../../lib/tx'
import { explorerUrl } from '../../wallet/chains'
import { AddressText } from '../AddressText'
import { CopyButton } from '../CopyButton'
import { Explained, FieldError, FieldLabel } from '../Explained'
import { ConnectDialog } from '../wallet/ConnectDialog'

/** What a second key does without the owner key: cancel a waiting change, freeze the wallet, or recover it. */
export type SecondKeyTask = { purpose: 'cancel'; entry: GuardEntry } | { purpose: 'freeze' } | { purpose: 'recover' }

interface SecondKeyDialogProps {
  open: boolean
  onClose: () => void
  chainId: number
  /** The wallet. */
  account: string
  guard: string
  protection: Protection
  task: SecondKeyTask | null
  /** The network's coin, for "pays its fee in ETH". */
  nativeTicker: string
  /** The /guard page for this task, for a guardian who isn't here. */
  guardianLink?: string
}

const TITLES = {
  cancel: 'Cancel this change?',
  freeze: 'Freeze your wallet?',
  recover: 'Hand your wallet to a new owner',
}

/**
 * A second key's action, which needs no owner key: for when the owner key is lost or stolen. A
 * passkey signs here and whichever wallet the browser connects sends it, paying its fee (a thief may
 * have emptied the owner address; any wallet works); or the guardian sends it from its own wallet.
 * A recovery takes both: the passkey signs, the guardian sends. Before them, the new owner signs
 * that it takes over this Mitfah account (free, no transaction): without that, the account doesn't
 * follow the wallet.
 */
export function SecondKeyDialog(props: SecondKeyDialogProps) {
  const mode = useLayoutMode()
  return (
    <Modal open={props.open} onClose={props.onClose} size={mode === 'mobile' ? 'full' : 'sm'}>
      {/* Mounted per opening, so each starts clean. */}
      {props.open && props.task && <SecondKeyBody {...props} task={props.task} />}
    </Modal>
  )
}

function SecondKeyBody({
  onClose,
  chainId,
  account,
  guard,
  protection,
  task,
  nativeTicker,
  guardianLink,
}: SecondKeyDialogProps & { task: SecondKeyTask }) {
  const { address, isConnected } = useConnection()
  const [connectOpen, setConnectOpen] = useState(false)
  const [newOwner, setNewOwner] = useState('')
  const [problem, setProblem] = useState<string | null>(null)
  const [recovered, setRecovered] = useState<string | null>(null)
  // The new owner's signed consent to take over this account, for the address it was signed by.
  const [consent, setConsent] = useState<{ newOwner: string; signature: string; issued_at: number } | null>(null)
  const { mutateAsync: signMessageAsync } = useSignMessage()
  // Which way the last send went, so only its button spins.
  const [way, setWay] = useState<'passkey' | 'guardian' | null>(null)
  const send = useGuardSend(chainId)
  const toaster = useToaster()
  const navigate = useNavigate()
  const { signOut } = useAuth()
  const guardian = protection.guardian
  const guardianHere = same(address, guardian)

  const ownerProblem = task.purpose === 'recover' ? newOwnerProblem(newOwner, account, guardian) : null
  const target = task.purpose === 'recover' && ownerProblem === null ? getAddress(newOwner.trim()) : null
  let request: GuardSignRequest | null = null
  let expected: Expected | null = null
  if (task.purpose === 'cancel') {
    request = { purpose: 'cancel', entry_id: task.entry.id }
    expected = { purpose: 'cancel', entryId: task.entry.id }
  } else if (task.purpose === 'freeze') {
    request = { purpose: 'freeze' }
    expected = { purpose: 'freeze', account }
  } else if (target && guardian) {
    request = { purpose: 'recover', new_owner: target }
    expected = { purpose: 'recover', account, newOwner: target }
  }
  const options = useSignOptions(chainId, request)
  const passkey = options.data?.passkey ?? null
  // Only the consent of the address typed in now counts: another address undoes it.
  const agreed = consent && target && same(consent.newOwner, target) ? consent : null
  const ownerHere = !!target && same(address, target)

  // The new owner's consent: a plain message its own key signs, so the wallet must be on it.
  const agree = useMutation({
    networkMode: 'always',
    mutationFn: async ({ owner, message, issued_at }: { owner: `0x${string}`; message: string; issued_at: number }) => {
      const signature = await signMessageAsync({ message, account: owner })
      return { newOwner: owner, signature, issued_at }
    },
    onSuccess: setConsent,
  })

  // A recovery's passkey half, signed and built for the guardian to send.
  const recovery = useMutation({
    networkMode: 'always',
    mutationFn: (built: Promise<RecoverTx & { deadline: number; newOwner: string }>) => built,
  })

  /** The sign options checked against this task, or null (and why) when they can't be used yet. */
  const checked = () => {
    setProblem(null)
    const fresh = freshSignOptions(options)
    if (!fresh || !expected) {
      setProblem('Getting it ready. Try again in a moment.')
      return null
    }
    try {
      checkSignOptions(fresh, expected, chainId, guard)
    } catch (e) {
      setProblem(errorText(e))
      return null
    }
    return fresh
  }

  const done = (text: string) => {
    toaster.push(
      <Message type="success" showIcon closable>
        {text}
      </Message>,
      { placement: 'topCenter', duration: 6000 },
    )
    onClose()
  }
  const doneText =
    task.purpose === 'cancel'
      ? `Cancelled: ${task.entry.description}. It won't run.`
      : 'Wallet frozen. Everything waiting is cancelled, and every change now needs a second key.'

  // From the tap: the passkey prompt opens inside it, before anything is awaited.
  const cancelOrFreezeWithPasskey = () => {
    if (task.purpose === 'recover' || !address) return
    const fresh = checked()
    if (!fresh?.passkey) return
    const sender = address
    setWay('passkey')
    const what = task.purpose === 'cancel' ? ({ purpose: 'cancel', entry_id: task.entry.id } as const) : ({ purpose: 'freeze' } as const)
    const build = signWithPasskey(fresh.passkey)
      .then(credential => prepareSigned(chainId, what, fresh.deadline, { credential }, sender))
      .then(signed => {
        checkGuardTx(signed.tx, guard)
        return signed.tx
      })
    send.mutate(build, { onSuccess: () => done(doneText) })
  }

  /** The guardian needs no signature but its wallet's: it calls the guard itself. */
  const cancelOrFreezeAsGuardian = () => {
    if (task.purpose === 'recover' || !guardianHere) return
    setProblem(null)
    setWay('guardian')
    const data =
      task.purpose === 'cancel'
        ? encodeFunctionData({ abi: GUARD_ABI, functionName: 'cancel', args: [task.entry.id as Hex] })
        : encodeFunctionData({ abi: GUARD_ABI, functionName: 'freeze', args: [account as Hex] })
    send.mutate(Promise.resolve({ to: guard, data }), { onSuccess: () => done(doneText) })
  }

  const signConsent = () => {
    if (!target || !ownerHere) return
    setProblem(null)
    const fresh = freshSignOptions(options)
    if (!fresh?.consent) {
      setProblem('Getting it ready. Try again in a moment.')
      return
    }
    agree.mutate({ owner: target, message: fresh.consent.message, issued_at: fresh.consent.issued_at })
  }

  const signRecovery = () => {
    if (!target || !agreed) return
    if (Date.now() / 1000 - agreed.issued_at > CONSENT_USABLE_SECS) {
      setConsent(null)
      setProblem("The new owner's signature has run out. Sign it again.")
      return
    }
    const fresh = checked()
    if (!fresh?.passkey) return
    recovery.mutate(
      signWithPasskey(fresh.passkey)
        .then(credential => prepareRecover(chainId, target, fresh.deadline, credential, agreed))
        .then(built => {
          checkGuardTx(built.tx, guard, guardian ?? undefined)
          return { ...built, deadline: fresh.deadline, newOwner: target }
        }),
    )
  }

  const sendRecovery = () => {
    if (!recovery.data || !guardianHere) return
    setProblem(null)
    const newOwnerAddress = recovery.data.newOwner
    send.mutate(Promise.resolve(recovery.data.tx), {
      onSuccess: answer => setRecovered(answer.recovered ?? newOwnerAddress),
    })
  }

  const recoveryLink =
    recovery.data &&
    `${window.location.origin}/guard?chain=${chainId}&wallet=${account}&do=recover&owner=${recovery.data.newOwner}&deadline=${recovery.data.deadline}&sig=${recovery.data.passkey_signature}`

  const busy = send.isPending
  const failure = send.error ?? recovery.error ?? agree.error
  const sentLink = send.txHash ? explorerUrl(chainId, 'tx', send.txHash) : null

  const connectRow = !isConnected ? (
    <Button onClick={() => setConnectOpen(true)}>Connect a wallet</Button>
  ) : (
    <Text size="sm" muted>
      Sending from <AddressText address={address!} />
    </Text>
  )

  if (recovered) {
    return (
      <>
        <Modal.Header>
          <Modal.Title>Wallet recovered</Modal.Title>
        </Modal.Header>
        <Modal.Body>
          <Message type="success" showIcon>
            Your wallet now belongs to <AddressText address={recovered} />. Sign in to Mitfah with that address to keep
            using it.
          </Message>
          <Text className="mf-settings-note">
            Everything signed in to your account is signed out, connected AI apps and access tokens too. Your Telegram
            link stays: once you are signed in, check in Settings that it is your own chat.
          </Text>
        </Modal.Body>
        <Modal.Footer className="mf-modal-actions">
          <Button
            appearance="primary"
            onClick={() => {
              void signOut().finally(() => navigate('/login', { replace: true }))
            }}
          >
            Sign in as the new owner
          </Button>
        </Modal.Footer>
      </>
    )
  }

  return (
    <>
      <Modal.Header>
        <Modal.Title>{TITLES[task.purpose]}</Modal.Title>
      </Modal.Header>
      <Modal.Body className="mf-second-key">
        {task.purpose === 'cancel' && (
          <Text>
            <strong>{task.entry.description}</strong> will never run. A passkey or your guardian cancels it; your owner key
            isn't needed.
          </Text>
        )}
        {task.purpose === 'freeze' && (
          <Text>
            Everything waiting is cancelled and nothing leaves on your owner key alone. Every change then needs a second
            key, until your owner key and a second key unfreeze it.
          </Text>
        )}
        {task.purpose === 'recover' && (
          <>
            <Text>
              Lost your owner key, or someone else has it? A passkey and your guardian together hand the wallet to a new
              owner address. Everything waiting is cancelled.
            </Text>
            {!guardian && (
              <Message type="info" showIcon className="mf-settings-note">
                This wallet has no guardian, so it can't be recovered. A passkey can still cancel changes and freeze it.
              </Message>
            )}
            {guardian && (
              <Form fluid className="mf-settings-note" onSubmit={() => undefined}>
                <Form.Group controlId="recover-new-owner">
                  <FieldLabel help="A wallet address only you hold. Not the old owner, and not your guardian.">
                    New owner
                  </FieldLabel>
                  <Input
                    id="recover-new-owner"
                    value={newOwner}
                    placeholder="0x…"
                    autoComplete="off"
                    spellCheck={false}
                    disabled={agree.isPending || recovery.isPending || recovery.isSuccess}
                    onChange={setNewOwner}
                    aria-describedby={describedBy('recover-new-owner', newOwner.trim() ? ownerProblem : null)}
                    aria-invalid={!!newOwner.trim() && !!ownerProblem}
                  />
                  {newOwner.trim() && ownerProblem && <FieldError>{ownerProblem}</FieldError>}
                </Form.Group>
              </Form>
            )}
          </>
        )}

        {task.purpose !== 'recover' && (
          <>
            <section className="mf-second-key-way">
              <Explained level={3} title="With a passkey">
                Any wallet you connect sends it and pays its fee, a little {nativeTicker}. Your owner address works too,
                unless a thief emptied it.
              </Explained>
              {options.isSuccess && !passkey && (
                <Text size="sm" muted>
                  None of your passkeys is on this wallet.
                </Text>
              )}
              <div className="mf-guard-actions">
                {connectRow}
                <Button
                  appearance="primary"
                  color={task.purpose === 'freeze' ? 'red' : undefined}
                  loading={busy && way === 'passkey'}
                  disabled={!passkey || !isConnected || busy}
                  onClick={cancelOrFreezeWithPasskey}
                >
                  {task.purpose === 'cancel' ? 'Cancel with a passkey' : 'Freeze with a passkey'}
                </Button>
              </div>
            </section>
            {guardian && (
              <section className="mf-second-key-way">
                <Explained level={3} title="As your guardian">
                  Connect your guardian, <AddressText address={guardian} />, and send it from there. It pays the fee.
                </Explained>
                <div className="mf-guard-actions">
                  <Button
                    appearance={passkey ? 'default' : 'primary'}
                    color={task.purpose === 'freeze' ? 'red' : undefined}
                    loading={busy && way === 'guardian'}
                    disabled={!guardianHere || busy}
                    onClick={cancelOrFreezeAsGuardian}
                  >
                    {task.purpose === 'cancel' ? 'Cancel as guardian' : 'Freeze as guardian'}
                  </Button>
                  {guardianLink && (
                    <CopyButton value={guardianLink} label="Link for your guardian" text="Copy a link for your guardian" />
                  )}
                </div>
              </section>
            )}
          </>
        )}

        {task.purpose === 'recover' && guardian && (
          <>
            <section className="mf-second-key-way">
              <Explained level={3} title="1. Your new owner agrees">
                Switch your wallet to the new owner and sign. It's free, not a transaction: it says this Mitfah
                account moves to that address once the wallet is recovered.
              </Explained>
              <div className="mf-guard-actions">
                {!isConnected ? (
                  <Button onClick={() => setConnectOpen(true)}>Connect a wallet</Button>
                ) : (
                  target &&
                  !ownerHere &&
                  !agreed && (
                    <Text size="sm" muted>
                      Your wallet is on <AddressText address={address!} />. Switch it to the new owner.
                    </Text>
                  )
                )}
                <Button
                  appearance="primary"
                  loading={agree.isPending}
                  disabled={!target || !ownerHere || !options.data?.consent || !!agreed || recovery.isSuccess}
                  onClick={signConsent}
                >
                  {agreed ? 'Signed' : 'Sign as the new owner'}
                </Button>
              </div>
            </section>
            <section className="mf-second-key-way">
              <Explained level={3} title="2. Your passkey signs">
                It approves this new owner, for 30 minutes.
              </Explained>
              {options.isSuccess && !passkey && (
                <Text size="sm" muted>
                  None of your passkeys is on this wallet, so it can't be recovered from here.
                </Text>
              )}
              <div className="mf-guard-actions">
                <Button
                  appearance="primary"
                  loading={recovery.isPending}
                  disabled={!target || !agreed || !passkey || recovery.isSuccess}
                  onClick={signRecovery}
                >
                  {recovery.isSuccess ? 'Signed' : 'Sign with a passkey'}
                </Button>
              </div>
            </section>
            <section className="mf-second-key-way">
              <Explained level={3} title="3. Your guardian sends it">
                From its own wallet, <AddressText address={guardian} />, which pays the fee.
              </Explained>
              <div className="mf-guard-actions">
                <Button
                  appearance="primary"
                  loading={busy}
                  disabled={!recovery.isSuccess || !guardianHere || busy}
                  onClick={sendRecovery}
                >
                  Send as guardian
                </Button>
                {recoveryLink && (
                  <CopyButton value={recoveryLink} label="Link for your guardian" text="Copy a link for your guardian" />
                )}
              </div>
              {recovery.isSuccess && !guardianHere && (
                <Text size="sm" muted>
                  Connect your guardian here, or send it the link: it works for 30 minutes.
                </Text>
              )}
            </section>
          </>
        )}

        {send.phase === 'building' && <Loader className="mf-settings-note" content="Getting it ready…" />}
        {send.phase === 'sending' && <Loader className="mf-settings-note" content="Confirm in your wallet." />}
        {send.phase === 'confirming' && (
          <div className="mf-settings-note">
            <Loader content="Waiting for the network…" />{' '}
            {sentLink && (
              <a href={sentLink} target="_blank" rel="noreferrer">
                View the transaction
              </a>
            )}
          </div>
        )}
        {(problem || failure) && (
          <Message
            type={failure && isPasskeyError(failure, 'cancelled') ? 'info' : 'error'}
            showIcon
            className="mf-settings-note"
          >
            {failure
              ? isPasskeyError(failure)
                ? failure.message
                : isUserRejection(failure)
                  ? 'Cancelled — nothing was sent.'
                  : errorText(failure)
              : problem}
          </Message>
        )}
        {options.isError && (
          <Message type="error" showIcon className="mf-settings-note">
            {errorText(options.error)}
          </Message>
        )}
        <ConnectDialog
          open={connectOpen}
          onClose={() => setConnectOpen(false)}
          intro={
            task.purpose === 'recover'
              ? 'Connect the wallet that holds the new owner address. Signing is free.'
              : 'Choose any wallet to send this from. It pays the network fee.'
          }
        />
      </Modal.Body>
      <Modal.Footer className="mf-modal-actions">
        <Button appearance="subtle" onClick={onClose}>
          {busy ? 'Close' : 'Not now'}
        </Button>
      </Modal.Footer>
    </>
  )
}

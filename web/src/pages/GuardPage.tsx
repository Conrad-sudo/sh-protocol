import { useState } from 'react'
import { useQuery } from '@tanstack/react-query'
import { useNavigate, useSearchParams } from 'react-router'
import {
  BaseError,
  ContractFunctionRevertedError,
  createPublicClient,
  encodeFunctionData,
  http,
  isAddress,
  isHex,
  zeroAddress,
  type Address,
  type Hex,
  type PublicClient,
} from 'viem'
import { waitForTransactionReceipt } from 'viem/actions'
import { useConnection, useConnectorClient, useSendTransaction, useSwitchChain } from 'wagmi'
import { Button, Loader, Message, Text } from 'rsuite'
import { fetchChains } from '../api/chains'
import { useAuth } from '../auth/useAuth'
import { useSelectedChain } from '../chain/useSelectedChain'
import { telegramBrowser, browserUrl } from '../confirm/browser'
import { AddressText } from '../components/AddressText'
import { EmptyState } from '../components/EmptyState'
import { Explained } from '../components/Explained'
import { GlassPanel } from '../components/Glass'
import { StatusTag } from '../components/StatusTag'
import { ConnectDialog } from '../components/wallet/ConnectDialog'
import { formatDateTime, formatTimeLeft } from '../lib/format'
import { same } from '../lib/guard'
import { GUARD_ABI, WALLET_ABI } from '../lib/guardAbi'
import { errorText, isUserRejection } from '../lib/tx'
import { chainById, chainName, explorerUrl, isSupportedChainId } from '../wallet/chains'
import { WalletProvider } from '../wallet/WalletProvider'

/*
 * The page a theft-protection alert links to (app/guard_watch.py guard_link):
 *
 *   /guard?chain=<id>&wallet=<address>&entry=<id>   cancel a waiting change
 *   /guard?chain=<id>&wallet=<address>&do=freeze    freeze the wallet
 *   /guard?chain=<id>&wallet=<address>              the protection as it is
 *   ...&do=recover&owner=<new>&deadline=<secs>&sig=<passkey signature>
 *                                                   a recovery the wallet's passkey signed, for the
 *                                                   guardian to send (made in Controls)
 *
 * It reads the chain itself and needs no sign-in, so it works while Mitfah's server is down, and for
 * a guardian with no Mitfah account: the guardian sends cancel, freeze or recover from its own
 * wallet, which pays the fee. A passkey's way (any wallet sends it) is in the app, behind sign-in.
 */

const ENTRY_ID = /^0x[0-9a-fA-F]{64}$/

type Link =
  | { kind: 'overview' }
  | { kind: 'cancel'; entry: Hex }
  | { kind: 'freeze' }
  | { kind: 'recover'; newOwner: Address; deadline: number; signature: Hex }

interface ParsedLink {
  chainId: number
  wallet: Address
  link: Link
}

/** The link's parts, or null for one that is incomplete or not for a network this app knows. */
function parse(params: URLSearchParams): ParsedLink | null {
  const chainId = Number(params.get('chain'))
  const wallet = params.get('wallet') ?? ''
  if (!Number.isInteger(chainId) || !isSupportedChainId(chainId) || !isAddress(wallet, { strict: false })) return null
  const entry = params.get('entry')
  const action = params.get('do')
  if (entry) return ENTRY_ID.test(entry) ? { chainId, wallet, link: { kind: 'cancel', entry: entry as Hex } } : null
  if (action === 'freeze') return { chainId, wallet, link: { kind: 'freeze' } }
  if (action === 'recover') {
    const newOwner = params.get('owner') ?? ''
    const deadline = Number(params.get('deadline'))
    const signature = params.get('sig') ?? ''
    if (!isAddress(newOwner, { strict: false }) || !Number.isInteger(deadline) || !isHex(signature) || signature.length < 132) {
      return null
    }
    return { chainId, wallet, link: { kind: 'recover', newOwner, deadline, signature } }
  }
  return action ? null : { chainId, wallet, link: { kind: 'overview' } }
}

/** The guard's refusals a guardian's own call can meet, in plain words. */
const REFUSALS: Record<string, string> = {
  OwnerGuard_Off: 'Theft protection is off on this wallet.',
  OwnerGuard_NotGuardian: "The connected wallet isn't this wallet's guardian.",
  OwnerGuard_UnknownEntry: 'Nothing is waiting under this link any more.',
  OwnerGuard_InvalidApproval: "The passkey's signature doesn't match this recovery. Ask for a new link.",
  OwnerGuard_SignatureExpired: 'This link has expired. Ask for a new one.',
  OwnerGuard_InvalidNewOwner: "That new owner can't be used: not the wallet itself, its guardian or the zero address.",
}

function refusal(error: unknown): string {
  if (error instanceof BaseError) {
    const reverted = error.walk(e => e instanceof ContractFunctionRevertedError)
    const name = reverted instanceof ContractFunctionRevertedError ? reverted.data?.errorName : undefined
    if (name && REFUSALS[name]) return REFUSALS[name]
  }
  return errorText(error)
}

const readers = new Map<number, Promise<PublicClient>>()

/**
 * Reads from this server's fork of the network when it has one (the API says), else the network's
 * public RPC. Worked out once per network and page.
 */
function readerFor(chainId: number): Promise<PublicClient> {
  let reader = readers.get(chainId)
  if (!reader) {
    reader = (async () => {
      let rpcUrl: string | undefined
      try {
        const timeout = new Promise<never>((_, reject) => setTimeout(() => reject(new Error('timeout')), 3_000))
        const chains = await Promise.race([fetchChains(), timeout])
        rpcUrl = chains.find(chain => chain.chain_id === chainId)?.rpc_url ?? undefined
      } catch {
        // Mitfah's server is down: a live network's public RPC still answers.
      }
      return createPublicClient({ chain: chainById(chainId), transport: http(rpcUrl) }) as PublicClient
    })()
    readers.set(chainId, reader)
  }
  return reader
}

/** Test-runs the guardian's call, so one the guard would refuse is said before any fee. */
async function simulate(reader: PublicClient, guard: Address, account: Address, wallet: Address, link: Link) {
  const contract = { address: guard, abi: GUARD_ABI, account } as const
  if (link.kind === 'cancel') await reader.simulateContract({ ...contract, functionName: 'cancel', args: [link.entry] })
  else if (link.kind === 'recover') {
    await reader.simulateContract({
      ...contract,
      functionName: 'recover',
      args: [wallet, link.newOwner, link.deadline, link.signature],
    })
  } else await reader.simulateContract({ ...contract, functionName: 'freeze', args: [wallet] })
}

interface GuardRead {
  guard: Address | null
  owner: Address
  guardian: Address | null
  waitSecs: number
  frozen: boolean
  turnOffAt: number
  /** The waiting change the link names, or null when nothing is waiting under it (or none was named). */
  entry: { readyAt: number } | null
  /** The chain's time, in seconds. */
  now: number
}

async function readGuard(client: PublicClient, wallet: Address, entry: Hex | null): Promise<GuardRead> {
  const [owner, block] = await Promise.all([
    client.readContract({ address: wallet, abi: WALLET_ABI, functionName: 'owner' }),
    client.getBlock(),
  ])
  const now = Number(block.timestamp)
  let guard: Address | null = null
  try {
    guard = await client.readContract({ address: wallet, abi: WALLET_ABI, functionName: 'OWNER_GUARD' })
  } catch {
    // A wallet from before theft protection has no guard.
  }
  if (!guard || guard === zeroAddress) {
    return { guard: null, owner, guardian: null, waitSecs: 0, frozen: false, turnOffAt: 0, entry: null, now }
  }
  const [protection, turnOffAt, waiting] = await Promise.all([
    client.readContract({ address: guard, abi: GUARD_ABI, functionName: 'protectionOf', args: [wallet] }),
    client.readContract({ address: guard, abi: GUARD_ABI, functionName: 'turnOffAt', args: [wallet] }),
    entry ? client.readContract({ address: guard, abi: GUARD_ABI, functionName: 'entryOf', args: [entry] }) : null,
  ])
  return {
    guard,
    owner,
    guardian: protection.guardian === zeroAddress ? null : protection.guardian,
    waitSecs: protection.waitSeconds,
    frozen: protection.frozen,
    turnOffAt: Number(turnOffAt),
    entry: waiting && same(waiting.account, wallet) ? { readyAt: Number(waiting.readyAt) } : null,
    now,
  }
}

export function GuardPage() {
  const [params] = useSearchParams()
  const parsed = parse(params)
  return (
    <div className="mf-guard-page">
      <title>Theft protection · Mitfah</title>
      {/* The link names a wallet: it has no place in a search index. */}
      <meta name="robots" content="noindex, nofollow" />
      {parsed ? (
        <WalletProvider>
          <GuardLink {...parsed} />
        </WalletProvider>
      ) : (
        <EmptyState level={1} title="This link isn't complete">
          Open the whole link from your alert, or open Theft protection in Controls.
        </EmptyState>
      )}
    </div>
  )
}

function GuardLink({ chainId, wallet, link }: ParsedLink) {
  const entry = link.kind === 'cancel' ? link.entry : null
  const read = useQuery({
    queryKey: ['guard-page', chainId, wallet, entry],
    queryFn: async () => readGuard(await readerFor(chainId), wallet, entry),
    refetchInterval: 30_000,
    retry: 1,
  })
  const inTelegram = typeof window !== 'undefined' ? telegramBrowser() : null

  return (
    <GlassPanel bordered className="mf-card mf-guard-card" header={<Heading link={link} />}>
      <Text>
        The Mitfah wallet <AddressText address={wallet} /> on {chainName(chainId)}.
      </Text>
      {inTelegram && (
        <Message type="info" showIcon className="mf-settings-note">
          Wallet apps and passkeys don't work inside Telegram.{' '}
          <a href={browserUrl(window.location.href, inTelegram)}>Open this page in your browser</a>.
        </Message>
      )}
      {read.isPending ? (
        <Loader className="mf-settings-note" content={`Reading ${chainName(chainId)}…`} />
      ) : read.isError ? (
        <Message type="error" showIcon className="mf-settings-note">
          Couldn't read the wallet from {chainName(chainId)}: {errorText(read.error)}{' '}
          <Button appearance="link" size="sm" onClick={() => void read.refetch()}>
            Try again
          </Button>
        </Message>
      ) : (
        <GuardBody chainId={chainId} wallet={wallet} link={link} state={read.data} onChanged={() => void read.refetch()} />
      )}
    </GlassPanel>
  )
}

function Heading({ link }: { link: Link }) {
  const title = {
    overview: 'Theft protection',
    cancel: 'Cancel a waiting change',
    freeze: 'Freeze your wallet',
    recover: 'Recover a wallet',
  }[link.kind]
  return <h1 className="mf-guard-title">{title}</h1>
}

function GuardBody({
  chainId,
  wallet,
  link,
  state,
  onChanged,
}: ParsedLink & { state: GuardRead; onChanged: () => void }) {
  const { address, isConnected, chainId: connectedChainId } = useConnection()
  const { data: connectorClient } = useConnectorClient()
  const { mutateAsync: sendTransactionAsync } = useSendTransaction()
  const { mutateAsync: switchChainAsync } = useSwitchChain()
  const { status } = useAuth()
  const { walletChains, setChainId } = useSelectedChain()
  const navigate = useNavigate()
  const [connectOpen, setConnectOpen] = useState(false)
  const [phase, setPhase] = useState<'idle' | 'checking' | 'sending' | 'confirming' | 'done'>('idle')
  const [txHash, setTxHash] = useState<string | null>(null)
  const [problem, setProblem] = useState<string | null>(null)

  if (!state.guard || state.waitSecs === 0) {
    return (
      <Message type="info" showIcon className="mf-settings-note">
        This wallet has no theft protection on, so there is nothing to do here.
      </Message>
    )
  }
  const guard = state.guard
  const guardianHere = same(address, state.guardian)

  // What the guardian sends, if this link has anything to send.
  let data: Hex | null = null
  let doneText = ''
  let notice: { type: 'info' | 'warning'; text: string } | null = null
  if (link.kind === 'cancel') {
    if (!state.entry) {
      notice = {
        type: 'info',
        text: 'Nothing is waiting under this link: it already ran, was cancelled, or the wallet was frozen.',
      }
    } else {
      data = encodeFunctionData({ abi: GUARD_ABI, functionName: 'cancel', args: [link.entry] })
      doneText = "Cancelled. That change won't run."
    }
  } else if (link.kind === 'freeze' || link.kind === 'overview') {
    if (state.frozen) notice = { type: 'info', text: 'The wallet is frozen already.' }
    else {
      data = encodeFunctionData({ abi: GUARD_ABI, functionName: 'freeze', args: [wallet] })
      doneText = 'Frozen. Everything waiting is cancelled, and every change now needs a second key.'
    }
  } else if (state.now > link.deadline) {
    notice = { type: 'info', text: 'This link has expired. Ask for a new one.' }
  } else {
    data = encodeFunctionData({
      abi: GUARD_ABI,
      functionName: 'recover',
      args: [wallet, link.newOwner, link.deadline, link.signature],
    })
    doneText = 'Done. The wallet belongs to its new owner now.'
  }

  const send = async () => {
    if (!data || !address || !isSupportedChainId(chainId)) return
    setProblem(null)
    setTxHash(null)
    try {
      // Tried first, as this wallet: a call the guard would refuse is said now, before any fee.
      setPhase('checking')
      await simulate(await readerFor(chainId), guard, address, wallet, link)
      setPhase('sending')
      if (connectedChainId !== chainId) await switchChainAsync({ chainId })
      const hash = await sendTransactionAsync({ to: guard, data, chainId })
      setTxHash(hash)
      setPhase('confirming')
      // Through the wallet's own connection where there is one: it sent it, so its node is sure to
      // know it (on a local fork, the only node that does).
      const receipt = await waitForTransactionReceipt(connectorClient ?? (await readerFor(chainId)), {
        hash,
        timeout: 10 * 60_000,
      })
      if (receipt.status !== 'success') throw new Error("It didn't go through on the network, so nothing changed.")
      setPhase('done')
      onChanged()
    } catch (error) {
      setPhase('idle')
      setProblem(isUserRejection(error) ? 'Cancelled — nothing was sent.' : refusal(error))
    }
  }

  const sentLink = txHash ? explorerUrl(chainId, 'tx', txHash) : null
  const busy = phase === 'checking' || phase === 'sending' || phase === 'confirming'
  const openControls = () => {
    if (walletChains.includes(chainId)) setChainId(chainId)
    navigate('/controls')
  }

  return (
    <>
      <dl className="mf-summary mf-settings-note">
        <dt>Protection</dt>
        <dd>
          {state.frozen ? <StatusTag tone="danger">Frozen</StatusTag> : <StatusTag tone="success">On</StatusTag>}
        </dd>
        <dt>Guardian</dt>
        <dd>{state.guardian ? <AddressText address={state.guardian} /> : 'None'}</dd>
        {link.kind === 'cancel' && state.entry && (
          <>
            <dt>Waiting change</dt>
            <dd>
              {state.now >= state.entry.readyAt
                ? 'Ready to run now'
                : `Can run from ${formatDateTime(state.entry.readyAt * 1000)} (in ${formatTimeLeft((state.entry.readyAt - state.now) * 1000)})`}
            </dd>
          </>
        )}
        {link.kind === 'recover' && (
          <>
            <dt>New owner</dt>
            <dd>
              <AddressText address={link.newOwner} />
            </dd>
          </>
        )}
        {state.turnOffAt > 0 && (
          <>
            <dt>Turning off</dt>
            <dd>Requested: the owner key alone can turn it off from {formatDateTime(state.turnOffAt * 1000)}</dd>
          </>
        )}
      </dl>
      {state.turnOffAt > 0 && link.kind !== 'recover' && (
        <Message type="warning" showIcon className="mf-settings-note">
          A freeze doesn't stop a requested turn-off. If you didn't ask for it, the owner key and a second key can call it
          off, or a passkey and the guardian can recover the wallet, in Mitfah.
        </Message>
      )}

      {notice && phase !== 'done' && (
        <Message type={notice.type} showIcon className="mf-settings-note">
          {notice.text}
        </Message>
      )}
      {link.kind === 'cancel' && state.entry && (
        <Text className="mf-settings-note">
          If you didn't ask for this change, someone has your owner key: cancel it, then freeze the wallet.
        </Text>
      )}
      {link.kind === 'recover' && data && (
        <Text className="mf-settings-note">
          The wallet's passkey signed this. As its guardian, you send it: only if the wallet's owner asked you to. It works
          until {formatDateTime(link.deadline * 1000)}.
        </Text>
      )}

      {phase === 'done' ? (
        <Message type="success" showIcon className="mf-settings-note">
          {doneText}{' '}
          {sentLink && (
            <a href={sentLink} target="_blank" rel="noreferrer">
              View the transaction
            </a>
          )}
        </Message>
      ) : (
        data && (
          <section className="mf-second-key-way">
            <Explained level={2} title="As the guardian">
              {state.guardian ? (
                <>
                  Connect the guardian's wallet, <AddressText address={state.guardian} />, and send it. That wallet pays
                  the network fee.
                </>
              ) : (
                'This wallet has no guardian: a passkey does this, in Mitfah.'
              )}
            </Explained>
            {state.guardian && (
              <div className="mf-guard-actions">
                {!isConnected && <Button onClick={() => setConnectOpen(true)}>Connect a wallet</Button>}
                {isConnected && !guardianHere && (
                  <Text size="sm" muted>
                    Connected: <AddressText address={address!} />, not the guardian. Switch accounts in your wallet.
                  </Text>
                )}
                <Button
                  appearance="primary"
                  color={link.kind === 'recover' ? undefined : 'red'}
                  loading={busy}
                  disabled={!guardianHere}
                  onClick={() => void send()}
                >
                  {link.kind === 'cancel' ? 'Cancel it' : link.kind === 'recover' ? 'Send the recovery' : 'Freeze the wallet'}
                </Button>
              </div>
            )}
            {phase === 'sending' && <Loader className="mf-settings-note" content="Confirm in your wallet." />}
            {phase === 'confirming' && (
              <div className="mf-settings-note">
                <Loader content="Waiting for the network…" />{' '}
                {sentLink && (
                  <a href={sentLink} target="_blank" rel="noreferrer">
                    View the transaction
                  </a>
                )}
              </div>
            )}
          </section>
        )
      )}
      {problem && (
        <Message type="error" showIcon className="mf-settings-note">
          {problem}
        </Message>
      )}

      {link.kind !== 'recover' && (
        <section className="mf-second-key-way">
          <Explained level={2} title="With a passkey">
            In Mitfah: sign in, then use Theft protection in Controls. Any wallet you connect there sends it.
          </Explained>
          <div className="mf-guard-actions">
            {status === 'signedIn' ? (
              <Button onClick={openControls}>Open Controls</Button>
            ) : (
              <Button onClick={() => navigate(`/login?next=${encodeURIComponent('/controls')}`)}>Sign in to Mitfah</Button>
            )}
          </div>
        </section>
      )}
      <ConnectDialog
        open={connectOpen}
        onClose={() => setConnectOpen(false)}
        intro="Connect the guardian's wallet: it sends this and pays the network fee."
      />
    </>
  )
}

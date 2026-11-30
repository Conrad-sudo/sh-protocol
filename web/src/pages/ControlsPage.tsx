import { useState } from 'react'
import { Button } from 'rsuite'
import type { WalletState } from '../api/types'
import { useSelectedChain } from '../chain/useSelectedChain'
import { AdvancedPanel } from '../components/controls/AdvancedPanel'
import { AgentsPanel } from '../components/controls/AgentsPanel'
import { ConnectedAppsPanel } from '../components/controls/ConnectedAppsPanel'
import { ContactSignaturesPanel } from '../components/controls/ContactSignaturesPanel'
import { DevicesPanel } from '../components/controls/DevicesPanel'
import { EmergencyPanel } from '../components/controls/EmergencyPanel'
import { RecurringPanel } from '../components/controls/RecurringPanel'
import { SpendingPanel } from '../components/controls/SpendingPanel'
import { TheftProtectionPanel } from '../components/controls/TheftProtectionPanel'
import { TokenCapsPanel } from '../components/controls/TokenCapsPanel'
import { TokensPanel } from '../components/controls/TokensPanel'
import type { Confirmation } from '../components/controls/types'
import { ConfirmModal } from '../components/owner/ConfirmModal'
import { OwnerWalletBar } from '../components/owner/OwnerWalletBar'
import { WithdrawDrawer } from '../components/owner/WithdrawDrawer'
import { PageHeader } from '../components/PageHeader'
import { useOwnerAction, type OwnerTxRequest } from '../hooks/useOwnerAction'
import { useOwnerReadiness } from '../hooks/useOwnerReadiness'
import { useWalletView } from '../hooks/useWalletView'

const TITLE = 'Controls'
const DESCRIPTION = "Your wallet's rules. Your owner wallet signs every change."

/**
 * Everything the owner can change about the wallet: the brake, theft protection for the owner key
 * (whose second-key actions work without the owner wallet), the devices that approve payments,
 * the trading agents, the limit, what it counts, and the payments it makes by itself. Plus the AI
 * apps connected to the account, which are the account's rather than one wallet's, so they show even
 * with no wallet yet.
 */
export function ControlsPage() {
  const view = useWalletView()
  // Keyed by network: an owner transaction in flight on one network must not follow you to another.
  if (view.wallet) return <Controls key={view.wallet.chain_id} wallet={view.wallet} />
  return (
    <>
      <PageHeader title={TITLE} description={DESCRIPTION} />
      {view.fallback}
      <div className="mf-dashboard">
        <ConnectedAppsPanel />
      </div>
    </>
  )
}

function Controls({ wallet }: { wallet: WalletState }) {
  const { chain } = useSelectedChain()
  const tx = useOwnerAction(wallet.chain_id, wallet.owner)
  const readiness = useOwnerReadiness(wallet)
  const [withdrawOpen, setWithdrawOpen] = useState(false)
  // Kept after closing so the modal's text doesn't vanish while it animates out.
  const [confirmation, setConfirmation] = useState<Confirmation | null>(null)
  const [confirmOpen, setConfirmOpen] = useState(false)

  const panel = {
    wallet,
    tx,
    locked: readiness !== 'ready',
    start: (request: OwnerTxRequest) => void tx.run(request),
    ask: (next: Confirmation) => {
      setConfirmation(next)
      setConfirmOpen(true)
    },
  }

  return (
    <>
      <PageHeader
        title={TITLE}
        description={DESCRIPTION}
        actions={
          <Button appearance="ghost" onClick={() => setWithdrawOpen(true)}>
            Withdraw
          </Button>
        }
      />
      <div className="mf-dashboard">
        <OwnerWalletBar wallet={wallet} readiness={readiness} fork={chain?.fork ?? false} />
        <EmergencyPanel {...panel} />
        <TheftProtectionPanel {...panel} chain={chain} />
        <DevicesPanel {...panel} />
        <ConnectedAppsPanel />
        <AgentsPanel {...panel} chain={chain} />
        <SpendingPanel {...panel} />
        <TokensPanel {...panel} chain={chain} />
        <TokenCapsPanel {...panel} />
        <RecurringPanel {...panel} />
        <ContactSignaturesPanel {...panel} />
        <AdvancedPanel {...panel} chain={chain} />
      </div>
      {confirmation && (
        <ConfirmModal
          open={confirmOpen}
          title={confirmation.title}
          confirmLabel={confirmation.confirmLabel}
          tone="warning"
          onConfirm={() => ('run' in confirmation ? confirmation.run() : panel.start(confirmation.request))}
          onClose={() => setConfirmOpen(false)}
        >
          {confirmation.body}
        </ConfirmModal>
      )}
      <WithdrawDrawer
        key={wallet.chain_id}
        open={withdrawOpen}
        onClose={() => setWithdrawOpen(false)}
        wallet={wallet}
        chain={chain}
        tx={tx}
      />
    </>
  )
}

import { ApiError, apiFetch } from './client'
import type {
  AgentStop,
  AgentTxConfirmResult,
  Agents,
  Allowlist,
  CustomToken,
  DeployConfirmResult,
  DeployPrepared,
  DeployRequest,
  OwnerAction,
  OwnerTxConfirmResult,
  PreparedOwnerTx,
  RecurringPayments,
  RecurringTxConfirmResult,
  SessionTxConfirmResult,
  Token,
  VoidContactsResult,
  WalletState,
} from './types'

/** Tokens a wallet on `chainId` can count toward its limit. */
export async function fetchTokens(chainId: number) {
  const { tokens } = await apiFetch<{ tokens: Token[] }>(`/api/tokens?chain_id=${chainId}`, { auth: false })
  return tokens
}

/**
 * Reads a token off the chain so the user can check it before adding it. Saves nothing. A token that
 * can't be added answers 400 with the reason, written for the user.
 */
export function lookupCustomToken(chainId: number, address: string) {
  return apiFetch<CustomToken>('/api/tokens/custom/lookup', {
    method: 'POST',
    body: { chain_id: chainId, address },
  })
}

/** Adds a token to the account's list for `chainId`. The server checks it again on chain. */
export function addCustomToken(chainId: number, address: string) {
  return apiFetch<CustomToken>('/api/tokens/custom', { method: 'POST', body: { chain_id: chainId, address } })
}

/** Takes a token off the account's list. The tokens stay in the wallet. A 404 means it was already gone. */
export function removeCustomToken(chainId: number, address: string) {
  return apiFetch<{ status: 'deleted' }>(`/api/tokens/custom/${chainId}/${address}`, { method: 'DELETE' })
}

/** Builds the unsigned deployWallet transaction for the user's own wallet to sign. */
export function prepareDeploy(body: DeployRequest, signal?: AbortSignal) {
  return apiFetch<DeployPrepared>('/api/deploy', { method: 'POST', body, signal })
}

/** Records the wallet once the deploy has mined. Answers `pending` (HTTP 202) until then. */
export function confirmDeploy(
  body: { chain_id: number; deployer: string; tx_hash: string; predicted_address: string },
  signal?: AbortSignal,
) {
  return apiFetch<DeployConfirmResult>('/api/deploy/confirm', { method: 'POST', body, signal })
}

/** The wallet's state on `chainId`, or null when the account has no wallet there (404). */
export async function fetchWallet(chainId: number): Promise<WalletState | null> {
  try {
    return await apiFetch<WalletState>(`/api/wallet/${chainId}`)
  } catch (error) {
    if (error instanceof ApiError && error.status === 404) return null
    throw error
  }
}

/** The wallet's contract allowlist on `chainId`, each entry named, and the contracts worth adding. */
export function fetchAllowlist(chainId: number) {
  return apiFetch<Allowlist>(`/api/wallet/${chainId}/allowlist`)
}

/** The endpoint and body that prepare `action`. */
function ownerActionRequest(chainId: number, action: OwnerAction): [string, object] {
  const chain_id = chainId
  switch (action.kind) {
    case 'pause':
    case 'unpause':
      return [`/api/wallet/${action.kind}/prepare`, { chain_id }]
    case 'withdraw':
      return ['/api/wallet/withdraw/prepare', { chain_id, token: action.token, amount: action.amount, to: action.to }]
    case 'watched-token':
      return ['/api/wallet/watched-tokens/prepare', { chain_id, token: action.token, action: action.action }]
    case 'native-metering':
      return ['/api/wallet/native-metering/prepare', { chain_id, metered: action.metered }]
    case 'token-cap':
      return action.action === 'set'
        ? ['/api/wallet/token-caps/prepare', { chain_id, token: action.token, action: 'set', limit: action.limit }]
        : ['/api/wallet/token-caps/prepare', { chain_id, token: action.token, action: 'remove' }]
    case 'daily-limit':
      return ['/api/wallet/daily-limit/prepare', { chain_id, daily_limit_usd: action.dailyLimitUsd }]
    case 'window':
      return ['/api/wallet/window-duration/prepare', { chain_id, window_secs: action.windowSecs }]
    case 'session':
      switch (action.action) {
        case 'add':
          return ['/api/wallet/session/prepare', { chain_id, action: 'add', key_id: action.keyId, ttl_secs: action.ttlSecs }]
        case 'remove':
          return ['/api/wallet/session/prepare', { chain_id, action: 'remove', key_id: action.keyId }]
        case 'remove_all':
          return ['/api/wallet/session/prepare', { chain_id, action: 'remove_all' }]
      }
    case 'trusted-spender':
      return ['/api/wallet/trusted-spenders/prepare', { chain_id, spender: action.spender, action: action.action }]
    case 'max-gas':
      return ['/api/wallet/max-op-gas-cost/prepare', { chain_id, max_cost_eth: action.maxCostEth }]
    case 'gas-budget':
      return ['/api/wallet/session-gas-budget/prepare', { chain_id, budget_eth: action.budgetEth }]
    case 'allowlist':
      return ['/api/wallet/allowlist/prepare', { chain_id, action: action.action, targets: action.targets }]
    case 'recurring':
      return action.action === 'create'
        ? [
            '/api/wallet/recurring/prepare',
            {
              chain_id,
              token: action.token,
              amount: action.amount,
              to: action.to,
              interval_secs: action.intervalSecs,
              first_due: action.firstDue ?? null,
              end_at: action.endAt ?? null,
            },
          ]
        : ['/api/wallet/recurring/cancel/prepare', { chain_id, schedule_id: action.scheduleId }]
    case 'agent':
      return action.action === 'remove'
        ? ['/api/wallet/agents/prepare', { chain_id, action: 'remove', agent: action.agent }]
        : [
            '/api/wallet/agents/prepare',
            { chain_id, action: action.action, agent: action.agent, limit_usd: action.limitUsd, days: action.days },
          ]
    case 'void-contacts':
      return ['/api/contacts/void/prepare', { chain_id }]
    case 'guard':
      switch (action.action) {
        case 'run':
          return ['/api/wallet/guard/prepare', { chain_id, action: 'run', target: action.target, data: action.data }]
        case 'set_guardian':
          return ['/api/wallet/guard/prepare', { chain_id, action: 'set_guardian', guardian: action.guardian }]
        case 'set_wait':
          return ['/api/wallet/guard/prepare', { chain_id, action: 'set_wait', wait_secs: action.waitSecs }]
        case 'set_no_wait':
          return ['/api/wallet/guard/prepare', { chain_id, action: 'set_no_wait', no_wait_bps: action.noWaitBps }]
        default:
          return ['/api/wallet/guard/prepare', { chain_id, action: action.action }]
      }
  }
}

/** confirmOwnerTx for voiding the wallet's contact signatures: it goes to the spending-limit module. */
export function confirmVoidContactsTx(body: { chain_id: number; tx_hash: string }, signal?: AbortSignal) {
  return apiFetch<VoidContactsResult | { status: 'pending'; tx_hash: string; seen: boolean }>(
    '/api/contacts/void/confirm',
    { method: 'POST', body, signal },
  )
}

/**
 * Builds an owner transaction for the user's own wallet to sign. The API test-runs it first, so a
 * change that would fail is refused here (400) with the reason, before the user pays for it. On a
 * wallet with theft protection on, a change the guard holds back answers with no `tx` and a `guard`
 * block instead: queue it, or get a second key's approval.
 */
export function prepareOwnerAction(chainId: number, action: OwnerAction, signal?: AbortSignal) {
  const [path, body] = ownerActionRequest(chainId, action)
  return apiFetch<PreparedOwnerTx>(path, { method: 'POST', body, signal })
}

/** Waits for an owner transaction. Answers `pending` (HTTP 202) until it has mined. */
export function confirmOwnerTx(body: { chain_id: number; tx_hash: string }, signal?: AbortSignal) {
  return apiFetch<OwnerTxConfirmResult>('/api/wallet/tx/confirm', { method: 'POST', body, signal })
}

/** The wallet's recurring payments, read from the chain: live ones first. */
export function fetchRecurring(chainId: number, signal?: AbortSignal) {
  return apiFetch<RecurringPayments>(`/api/wallet/${chainId}/recurring`, { signal })
}

/** confirmOwnerTx for creating or cancelling a recurring payment; answers with the schedules once mined. */
export function confirmRecurringTx(body: { chain_id: number; tx_hash: string }, signal?: AbortSignal) {
  return apiFetch<RecurringTxConfirmResult>('/api/wallet/recurring/confirm', { method: 'POST', body, signal })
}

/**
 * confirmOwnerTx for adding, renewing or revoking a device's passkey. Once mined it answers with the
 * wallet's keys as they are now, so the Devices card shows the change without another read.
 */
export function confirmSessionTx(body: { chain_id: number; tx_hash: string }, signal?: AbortSignal) {
  return apiFetch<SessionTxConfirmResult>('/api/wallet/session/confirm', { method: 'POST', body, signal })
}

/** The wallet's trading agents, read from the chain, with the names the owner gave them. */
export function fetchAgents(chainId: number, signal?: AbortSignal) {
  return apiFetch<Agents>(`/api/wallet/${chainId}/agents`, { signal })
}

/**
 * confirmOwnerTx for adding, changing or removing a trading agent. Once mined it answers with the
 * agents as they are now. `name` is an added agent's: Mitfah keeps it, the chain never sees it.
 */
export function confirmAgentTx(body: { chain_id: number; tx_hash: string; name?: string }, signal?: AbortSignal) {
  return apiFetch<AgentTxConfirmResult>('/api/wallet/agents/confirm', { method: 'POST', body, signal })
}

/** Renames an agent, in Mitfah's database only. */
export function renameAgent(chainId: number, agent: string, name: string) {
  return apiFetch<{ agent: string; name: string }>('/api/wallet/agents/rename', {
    method: 'POST',
    body: { chain_id: chainId, agent, name },
  })
}

/**
 * Quotes stopping an agent with a passkey: the wallet's own call that removes it, approved like a chat
 * card (startSign and finishSign, naming the quote). Nothing is sent yet. The server answers 400 with
 * the reason when a passkey can't do it (a paused wallet, no passkey on it, an allowlist that leaves
 * the agent module out), and 409 while the assistant is answering a message.
 */
export function stopAgent(chainId: number, agent: string, signal?: AbortSignal) {
  return apiFetch<AgentStop>('/api/wallet/agents/stop', { method: 'POST', body: { chain_id: chainId, agent }, signal })
}

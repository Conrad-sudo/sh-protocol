// Response shapes, mirroring app/api.py. Keep in step with the handlers named on each type.

/** _issue_session / refresh — the refresh token itself travels in an httpOnly cookie. */
export interface TokenResponse {
  access_token: string
  token_type: 'bearer'
  expires_in: number
  user_id: number
}

/** GET /api/me */
export interface Me {
  user_id: number
  /**
   * The address the account signs in as, which owns its wallets. Null only for an account from
   * Telegram-only days, which the web app can't sign in.
   */
  owner_addr: string | null
  telegram_linked: boolean
  /**
   * The username (no @) of this server's Telegram bot, or null when it runs none. The one bot serves
   * every network; /chain in the chat picks the one it acts on.
   */
  telegram_bot: string | null
  wallet_chains: number[]
}

/** POST /api/integrations/telegram/link — the link works once, for `expires_in` seconds. */
export interface TelegramLink {
  url: string
  nonce: string
  expires_in: number
}

/** A token this deployment can price, from GET /api/tokens. */
export interface Token {
  ticker: string
  address: string
  /**
   * The wrapped native token (WETH, WBNB): it counts toward the limit exactly when the native asset
   * does. It is never picked or dropped on its own: the native asset's one switch moves both.
   */
  follows_native?: boolean
}

/**
 * An unsigned transaction built by the API (_to_json_tx). Integers arrive as hex strings so a
 * browser never rounds them; the wallet fills in fees and nonce itself.
 */
export interface PreparedTx {
  to: string
  data: string
  value?: string
  gas?: string
  chainId?: string
  /** The address it was built for, when the API says. */
  from?: string
}

/** POST /api/deploy body. The user id is never sent — the API takes it from the token. */
export interface DeployRequest {
  chain_id: number
  deployer: string
  /** Whole dollars. */
  daily_limit_usd: number
  window_secs: number
  watched_tokens: Token[]
  /**
   * Whether the native asset (and its wrapped form with it) counts toward the limit. With this off
   * and no watched tokens, nothing counts, and `daily_limit_usd` may then be 0: no limit.
   */
  count_native: boolean
  /** Native-token amount as a decimal string, e.g. "0.05". */
  prefund_eth: string
  /**
   * The passkey made during onboarding, which the new wallet trusts from the start; null for a
   * wallet only its owner can use until a device is added in Controls.
   */
  key_id: string | null
  /** How long that passkey may approve payments, in seconds. */
  session_ttl_secs: number
  /** Theft protection for the owner key; left out for none (the owner key then acts at once). */
  protection?: ProtectionRequest
}

/**
 * Theft protection chosen at deploy (routes/deploy.py ProtectionRequest). It needs a second key: a
 * guardian, or the passkey the deploy approves (`key_id`).
 */
export interface ProtectionRequest {
  /** How long an owner change waits, in seconds (1 hour to 30 days). */
  wait_secs: number
  /** The share of each token's balance the owner key alone may take a day, in basis points (100 = 1%). */
  no_wait_bps: number
  /** An address the user holds apart from the owner key; null for none (passkeys are the only second keys). */
  guardian: string | null
}

export interface DeployPrepared {
  chain_id: number
  predicted_address: string
  watched_tokens: string[]
  tx: PreparedTx
}

/**
 * A wallet's theft protection on its guard (owner_guard.Protection.as_json). With it on, an owner
 * change that could move money or loosen a limit waits `wait_secs`, or runs at once with a second
 * key's approval: the guardian's, or a passkey the wallet trusts.
 */
export interface Protection {
  on: boolean
  /** Null: no guardian, so the wallet's passkeys are its only second keys and recovery is off. */
  guardian: string | null
  /** 0 while off. */
  wait_secs: number
  /** The share of each token's balance the owner key alone may take a day, in basis points. */
  no_wait_bps: number
  /** A second key froze it: nothing can be queued and every owner change needs a second key. */
  frozen: boolean
  /** Bumped by a freeze, an unfreeze, a recovery or a turn-off; every older waiting change is void. */
  epoch: number
}

/** Why the guard held an owner change back (owner_guard.Refusal). */
export type GuardReason =
  | 'must_wait'
  | 'waiting'
  | 'expired'
  | 'frozen'
  | 'needs_approval'
  | 'already_queued'
  | 'no_turn_off_request'
  | 'turn_off_not_ready'
  | 'turn_off_expired'
  | 'turn_off_already_requested'

/**
 * An owner change the guard holds back, in place of its transaction (routes/owner_tx.py guard_answer).
 * Both ways forward start from its exact call (`target`, `data`): queueing it (`queue_tx`, where
 * waiting is possible), or a second key's approval attached to it (POST /api/wallet/guard/sign/options).
 */
export interface GuardBlock {
  reason: GuardReason
  /** What the guard said, in words, with the ways forward. */
  message: string
  /** The wallet. */
  account: string
  guard: string | null
  /** The contract the call runs on: the wallet, one of its modules, or the guard itself. */
  target: string
  /** The owner's plain calldata. */
  data: string
  entry_id: string | null
  wait_secs: number
  /** Unix seconds: when a queued change, or a requested turn-off, can run. */
  ready_at: number | null
  /** How long a ready change stays runnable before it expires. */
  ready_for_secs: number
  /** The transaction that queues the change, already test-run; null where it can't be queued. */
  queue_tx: PreparedTx | null
  protection: Protection
  /** A withdrawal only: how much of this token can still leave at once, in its smallest unit. */
  no_wait_remaining_base_units?: string
}

/** An owner action's prepare: its transaction, or the guard's block instead of one. */
export type PreparedOwnerTx = { tx: PreparedTx; guard?: undefined } | { tx: null; guard: GuardBlock }

/** Which contract a waiting change runs on, and so where its Run is confirmed. */
export type GuardRunsOn = 'wallet' | 'guard' | 'agents' | 'recurring'

/** One change waiting on the guard, from GET /api/wallet/{chain_id}/guard. */
export interface GuardEntry {
  id: string
  target: string
  runs_on: GuardRunsOn
  data: string
  /** What it does, in words. */
  description: string
  queued_tx: string | null
  /** Unix seconds. */
  queued_at: number | null
  /** Unix seconds: when it can run. */
  ready_at: number
  /** Unix seconds: when it stops being runnable, and has to be queued again. */
  expires_at: number
  ready: boolean
  /** The /guard page for cancelling it, as the Telegram alert links it. */
  cancel_url: string
}

/** Something the guard did on this wallet, worded by the server; `text` is null when it couldn't be. */
export interface GuardEvent {
  event: string
  text: string | null
  tx_hash: string
  /** Unix seconds; null when not known. */
  mined_at: number | null
  block: number
}

/** GET /api/wallet/{chain_id}/guard. A wallet made before theft protection has `available` false. */
export interface GuardState {
  available: boolean
  guard: string | null
  protection: Protection
  /** Unix seconds: when a requested turn-off works; 0 for none. */
  turn_off_at: number
  entries: GuardEntry[]
  events: GuardEvent[]
  limits: {
    min_wait_secs: number
    max_wait_secs: number
    ready_for_secs: number
    turn_off_delay_secs: number
    bps: number
  }
  /** The /guard page that freezes the wallet. Absent without a guard. */
  freeze_url?: string
}

/** One of the owner's own guard transactions (POST /api/wallet/guard/prepare). */
export type GuardAction =
  | 'queue'
  | 'run'
  | 'set_guardian'
  | 'set_wait'
  | 'set_no_wait'
  | 'unfreeze'
  | 'request_turn_off'
  | 'cancel_turn_off'
  | 'turn_off'

/** What a second key signs: an owner call so it runs now, a waiting change's cancel, a freeze, or a recovery. */
export type SecondKeyPurpose = 'approve' | 'cancel' | 'freeze' | 'recover'

/** The EIP-712 typed data a second key signs (owner_guard.typed_data): plain JSON, bytes32 as 0x hex. */
export interface GuardTypedData {
  types: Record<string, { name: string; type: string }[]>
  primaryType: 'Approve' | 'Cancel' | 'Freeze' | 'Recover'
  domain: { name: string; version: string; chainId: number; verifyingContract: string }
  message: Record<string, string | number>
}

/** POST /api/wallet/guard/sign/options. */
export interface SignOptions {
  purpose: SecondKeyPurpose
  /** Unix seconds: the signature's deadline, which the answer repeats. */
  deadline: number
  /** The EIP-712 digest: what a passkey signs (its challenge) and the guard checks. */
  digest: string
  /** For the guardian's wallet (eth_signTypedData_v4). */
  typed_data: GuardTypedData
  guardian: string | null
  /** The passkey prompt, or null when none of the account's passkeys is on this wallet. */
  passkey: PasskeyPrompt | null
  /** A recovery's first step: what the NEW owner key signs. Null for the other purposes. */
  consent: RecoveryConsent | null
}

/**
 * The new owner's consent to a recovery: that it takes over this Mitfah account along with the
 * wallet. Signed as a plain message (personal_sign), free. Only Mitfah checks it: without it the
 * account doesn't follow the wallet, so nobody can pull a stranger's address into their account.
 */
export interface RecoveryConsent {
  message: string
  /** Unix seconds; the consent is good for half an hour from then. Sent back with the signature. */
  issued_at: number
}

/** A second key's answer to SignOptions, sent with the request it answers. */
export type SecondKeyAnswer = { credential: PasskeyAssertionJSON } | { signature: string }

/** What a second key signs for, as POST /api/wallet/guard/sign/options takes it. */
export type GuardSignRequest =
  | { purpose: 'approve'; target: string; data: string }
  | { purpose: 'cancel'; entry_id: string }
  | { purpose: 'freeze' }
  | { purpose: 'recover'; new_owner: string }

/** POST /api/wallet/guard/approval/attach: the owner's call with the approval on its end. */
export interface AttachedApproval {
  tx: PreparedTx
  approved_by: 'passkey' | 'guardian'
}

/** POST /api/wallet/guard/signed/prepare: a second key's cancel or freeze, for `from` to send and pay for. */
export interface SignedGuardTx {
  tx: PreparedTx
  from: string
  /** kind || signature, for sending it some other way. */
  approval: string
  purpose: 'cancel' | 'freeze'
}

/** POST /api/wallet/guard/recover/prepare: the recovery, for the guardian to send. */
export interface RecoverTx {
  tx: PreparedTx
  from: string
  passkey_signature: string
}

/** POST /api/wallet/guard/confirm: 202 while pending; once mined, the protection as it is now. */
export type GuardConfirmResult =
  | { status: 'pending'; tx_hash: string; seen?: boolean }
  | {
      status: 'confirmed'
      tx_hash: string
      /** A recovery's new owner: the account now signs in as this address. */
      recovered: string | null
      state: GuardState | null
    }

/**
 * POST /api/deploy/confirm: 202 while the transaction is pending, 200 once it has mined. `seen` as in
 * OwnerTxConfirmResult.
 */
export type DeployConfirmResult =
  | { status: 'pending'; tx_hash: string; seen?: boolean }
  | {
      status: 'deployed'
      chain_id: number
      wallet_address: string
      /** The passkey the wallet was created trusting, or null for an owner-only wallet. */
      key_id: string | null
      /** True once the wallet is seen trusting that passkey. */
      session_key_authorized: boolean
      /** Unix seconds: when that passkey stops approving payments. */
      session_key_expires_at: number | null
    }

/** GET /api/chains */
export interface Chain {
  chain_id: number
  name: string
  native_ticker: string | null
  /** True when this server points the chain at a local fork. */
  fork: boolean
  /** That fork's local node, for the user's wallet (each fork has its own port); null on a live chain. */
  rpc_url: string | null
  /**
   * The exchange contracts every new wallet here is deployed trusting, checksummed, in this order:
   * Uniswap V3's router then its positions contract, or PancakeSwap's router on BSC. Empty where the
   * network has no exchange.
   */
  default_spenders: string[]
  /** The exchange the assistant swaps and provides liquidity on, or null where it can do neither. */
  exchange: Exchange | null
}

/** Uniswap V3 on Ethereum, Sepolia, Arbitrum and Base; PancakeSwap V2 on BSC. */
export type Exchange = 'uniswap-v3' | 'pancakeswap-v2'

/** One row of GET /api/wallet/{chain_id} `balances`. A token that could not be read has `error`. */
/** A token the wallet limits in its own units, instead of counting it toward the USD limit. */
export interface TokenCap {
  /** null for a token Mitfah neither lists nor knows from the user's own list. */
  ticker: string | null
  address: string
  /** null when the token doesn't answer: its figures are then only known in base units. */
  decimals: number | null
  limit_raw: string
  remaining_raw: string
}

export interface TokenBalance {
  ticker: string
  /** null for the native asset. */
  address: string | null
  native: boolean
  /**
   * True for a token the user added by address that Mitfah doesn't list. It has no price, so it
   * never counts toward the spending limit. Absent (false) for the native asset and listed tokens.
   */
  custom?: boolean
  /**
   * The wrapped native token (WETH, WBNB): it counts toward the limit exactly when the native asset
   * does, so it comes off the dashboard only once that is switched off. Absent for the native asset.
   */
  follows_native?: boolean
  /** A custom token's own name(), when it has a readable one. */
  name?: string | null
  /**
   * True for the LP tokens of an exchange pool the assistant deposited into, named like "eth/usdc lp".
   * The row shows only while the wallet holds some. No price, and the assistant can't send it.
   */
  lp?: boolean
  /** An LP row's share of each of the pool's tokens right now; null when the pool couldn't be read. */
  underlying?: PoolShare[] | null
  decimals: number | null
  /** Integer string in the token's smallest unit. Display from this, never from `amount`. */
  raw: string | null
  amount: number | null
  error?: string
}

/** How much of one of a pool's tokens an LP row or a liquidity position holds. */
export interface PoolShare {
  ticker: string
  decimals: number
  /** Integer string in the token's smallest unit. */
  raw: string
}

/**
 * A Uniswap V3 liquidity position the wallet holds, from GET /api/wallet/{chain_id} `positions`: a
 * deposit into one pool that earns a share of its fees while the price stays between two bounds.
 * Listed only while it still holds liquidity or unclaimed fees, and only when the user knows both
 * of its tokens: anyone can send a position to any wallet.
 *
 * Prices are in whole tokens of `quote` per `base`, e.g. USDC per ETH. The native coin is named by
 * its own ticker ("eth"), never as its wrapped token.
 */
export interface Position {
  /** The position's NFT id. */
  id: number
  /** "eth/usdc": the base token, then the quote token. */
  pair: string
  base: string
  quote: string
  /** The pool's fee tier as a percentage: 0.05 for the 0.05% pool. */
  fee_pct: number
  /** The range's lower bound; 0 for a full-range position. */
  min_price: number
  /** The range's upper bound; null for a full-range position. */
  max_price: number | null
  full_range: boolean
  current_price: number
  /** True while the price is inside the range, the only time the position earns fees. */
  in_range: boolean
  /** What the position holds now: the base token first. */
  amounts: PoolShare[]
  /** Fees it has earned and nobody has collected yet: the base token first. */
  fees: PoolShare[]
}

/**
 * One key the wallet trusts, read off the chain (getSessions). Each is a passkey on one of the
 * user's devices: it approves the assistant's payments until `valid_until`.
 */
export interface SessionKey {
  /** keccak256(qx, qy): how the wallet names the key, 0x-prefixed. */
  key_id: string
  /** The device's name from the account's passkeys; null for a key granted outside Mitfah. */
  device_name: string | null
  /** The passkey's WebAuthn credential id (base64url); null for a key Mitfah doesn't know. */
  credential_id: string | null
  /** Unix seconds: when the wallet stops accepting this key. */
  valid_until: number
  expires_in_secs: number
  /** Still within its deadline. */
  active: boolean
  /** Still works, but runs out within `renewal_warning_secs`. */
  needs_renewal: boolean
}

/** GET /api/wallet/{chain_id} `session`: the devices that may approve payments from this wallet. */
export interface SessionBlock {
  /** The most keys a wallet holds at once (5). Adding one to a full wallet first drops expired keys. */
  max_keys: number
  /** The longest a grant may last, in seconds (90 days). */
  max_ttl_secs: number
  /** How close to its deadline a key counts as needing renewal, in seconds. */
  renewal_warning_secs: number
  keys: SessionKey[]
}

/** One of the account's passkeys, from GET /api/passkeys. A wallet trusts it only once its owner adds it. */
export interface Passkey {
  key_id: string
  /** Base64url. */
  credential_id: string
  device_name: string
  /** Unix seconds. */
  created_at: number
}

/** POST /api/passkeys/register: the passkey just saved, with its public key's coordinates (0x hex). */
export interface RegisteredPasskey extends Passkey {
  qx: string
  qy: string
}

/**
 * A new passkey as the browser made it (WebAuthn's RegistrationResponseJSON), binary fields in
 * base64url. The server checks it and keeps only the public key.
 */
export interface PasskeyRegistrationJSON {
  id: string
  rawId: string
  type: 'public-key'
  authenticatorAttachment?: string
  clientExtensionResults: Record<string, unknown>
  response: {
    clientDataJSON: string
    attestationObject: string
    transports?: string[]
    authenticatorData?: string
    publicKey?: string
    publicKeyAlgorithm?: number
  }
}

/** A passkey's signature over a challenge (WebAuthn's AuthenticationResponseJSON), binary fields in base64url. */
export interface PasskeyAssertionJSON {
  id: string
  rawId: string
  type: 'public-key'
  authenticatorAttachment?: string
  clientExtensionResults: Record<string, unknown>
  response: {
    clientDataJSON: string
    authenticatorData: string
    signature: string
    userHandle?: string
  }
}

/**
 * What a confirmation costs: the fees, network and Mitfah's together. `fees` is the one figure a
 * quote card shows (as QuoteOffer.fees); the totals are what it is written from.
 */
export interface SignCost {
  fees?: string
  total_usd?: number
  total_native?: number
  native_asset?: string
}

/** What the passkey prompt needs to sign a challenge: the shape POST /api/sign/start and POST /api/tokens/options share. */
export interface PasskeyPrompt {
  /** Base64url of the bytes the passkey signs. */
  challenge: string
  rp_id: string
  /** The passkeys that may answer. */
  allow_credentials: { type: 'public-key'; id: string; transports?: string[] }[]
  user_verification: 'required'
  timeout_ms: number
}

/**
 * POST /api/sign/start: the final transaction is built, and its hash is the challenge the passkey
 * signs (32 bytes). Starting again rebuilds it and the older `sign_id` stops working.
 * `allow_credentials` are the account's passkeys this wallet trusts now: only these can approve it.
 */
export interface SignStart extends PasskeyPrompt {
  sign_id: string
  /** Unix seconds: the quote's own deadline. */
  expires_at: number
  summary: {
    /** What it does, in one line, as the quote was written. */
    action: string
    /** The network's name, e.g. "Base". */
    network: string
    chain_id: number
    /** Where it was asked for: a Telegram card, an AI app over MCP, the web chat, or Controls. */
    origin?: 'telegram' | 'mcp' | 'web' | 'controls'
    cost: SignCost
  }
  /**
   * The Telegram bot's username (no @), for the confirm page's "Back to Telegram". Optional: when
   * the server leaves it out, the page says to switch back instead.
   */
  telegram_bot?: string | null
}

/** POST /api/sign/finish: the transaction is on the wire; `transaction_id` is the History row to follow. */
export interface SignFinish {
  status: 'sent'
  /** What happened, as the server worded it for the chat. */
  outcome: string
  transaction_id: number | null
}

/** GET /api/wallet/{chain_id} (get_wallet_state): everything the dashboard shows. */
export interface WalletState {
  chain_id: number
  chain_name: string
  address: string
  owner: string
  /** False when this account is not linked to the on-chain owner, so owner actions can't be offered. */
  is_owner: boolean
  paused: boolean
  spending: {
    /** False means the spending-limit hook is not installed: nothing caps the assistant. */
    hook_installed: boolean
    daily_limit_usd: number
    /** As stored on chain; stale once the period has ended (the next spend resets it). */
    spent_usd: number
    /** What the assistant may still spend now, with an ended period already counted as reset. */
    remaining_usd: number
    window_hours: number
    /** Unix seconds. The period ends `window_hours` later. */
    window_start: number
    /** Whether the native asset counts toward the limit: the owner's choice, switched in Controls. */
    native_metered: boolean
    /** ERC-20s that count toward the limit. The native asset is never listed: see `native_metered`. */
    watched_tokens: { ticker: string | null; address: string }[]
    /** Tokens with a limit in their own units instead. A token is on one list or the other. */
    token_caps: TokenCap[]
  }
  session: SessionBlock
  limits: {
    max_op_gas_cost_wei: string
    /**
     * The most the assistant's operations may pay in network fees per day, all together. Null for
     * a wallet made before the budget existed.
     */
    session_gas: {
      budget_wei: string
      remaining_wei: string
      /** Unix seconds: when what's been used comes back. Null while none of it is used. */
      refills_at: number | null
    } | null
    allowlist_enabled: boolean
    trusted_spenders: string[]
  }
  balances: TokenBalance[]
  /** The wallet's Uniswap V3 positions. Always empty on a network that doesn't use Uniswap V3. */
  positions: Position[]
  /**
   * Theft protection for the owner key, in brief (GET /api/wallet/{chain_id}/guard has the rest).
   * Null for a wallet made before it existed; absent from an older server.
   */
  protection?: Protection | null
}

/**
 * A change only the wallet's owner can sign. Each maps to one /api/wallet/…/prepare endpoint.
 * Tokens are tickers: the API resolves them for the chain ("eth" or the chain's own ticker for the
 * native asset, withdraw only). Decimal amounts travel as strings.
 */
export type OwnerAction =
  | { kind: 'pause' }
  | { kind: 'unpause' }
  | { kind: 'withdraw'; token: string; amount: string; to: string }
  | { kind: 'watched-token'; token: string; action: 'add' | 'remove' }
  /** Whether the native asset counts toward the limit. Its wrapped form moves with it, in the same transaction. */
  | { kind: 'native-metering'; metered: boolean }
  /** `token` may be an address. `limit` is whole tokens, as a decimal string. */
  | { kind: 'token-cap'; token: string; action: 'set'; limit: string }
  | { kind: 'token-cap'; token: string; action: 'remove' }
  | { kind: 'daily-limit'; dailyLimitUsd: number }
  | { kind: 'window'; windowSecs: number }
  /**
   * A device's passkey. `add` lets it approve payments for `ttlSecs`, and renews one the wallet
   * already trusts; `remove` revokes one; `remove_all` revokes every key at once.
   */
  | { kind: 'session'; action: 'add'; keyId: string; ttlSecs: number }
  | { kind: 'session'; action: 'remove'; keyId: string }
  | { kind: 'session'; action: 'remove_all' }
  | { kind: 'trusted-spender'; spender: string; action: 'add' | 'remove' }
  | { kind: 'max-gas'; maxCostEth: string }
  | { kind: 'gas-budget'; budgetEth: string }
  /**
   * The contract allowlist. `enable` lists `targets` and turns it on in one transaction (`targets` may
   * be empty when the list already has entries); `remove` takes exactly one; `disable` ignores them.
   */
  | { kind: 'allowlist'; action: 'enable' | 'add' | 'remove' | 'disable'; targets: string[] }
  /**
   * A recurring payment, signed on the wallet's recurring payments module. `create` pays `amount` of
   * `token` (a ticker, an address, or the native ticker) to the address `to` every `intervalSecs`,
   * from `firstDue` (Unix seconds; absent = now) until `endAt` (absent = until cancelled).
   */
  | {
      kind: 'recurring'
      action: 'create'
      token: string
      amount: string
      to: string
      intervalSecs: number
      firstDue?: number
      endAt?: number
    }
  | { kind: 'recurring'; action: 'cancel'; scheduleId: number }
  /**
   * A trading agent, signed on the wallet's agent module. `add` lets the key at `agent` trade up to
   * `limitUsd` (a decimal string) per period of the wallet's limit, for `days` from now; `update`
   * changes both for one already added; `remove` takes it off. `name` is for an add: kept in Mitfah's
   * database once the transaction is confirmed, never sent to the chain.
   */
  | { kind: 'agent'; action: 'add'; agent: string; limitUsd: string; days: number; name?: string }
  | { kind: 'agent'; action: 'update'; agent: string; limitUsd: string; days: number }
  | { kind: 'agent'; action: 'remove'; agent: string }
  /**
   * Voids, on this network's wallet, every contact signature made until now: the wallet then pays only
   * contacts signed again afterwards. Sent to the wallet's spending-limit module.
   */
  | { kind: 'void-contacts' }
  /**
   * One of the owner's own theft-protection transactions (POST /api/wallet/guard/prepare). `run` is a
   * waiting change's own call, so it carries the change's `target` and `data`, and `runsOn` says where
   * it is confirmed. Every setting is itself held back like any owner change.
   */
  | { kind: 'guard'; action: 'run'; target: string; data: string; runsOn: GuardRunsOn; entryId?: string }
  | { kind: 'guard'; action: 'set_guardian'; guardian: string | null }
  | { kind: 'guard'; action: 'set_wait'; waitSecs: number }
  | { kind: 'guard'; action: 'set_no_wait'; noWaitBps: number }
  | { kind: 'guard'; action: 'unfreeze' | 'request_turn_off' | 'cancel_turn_off' | 'turn_off' }

/** One recurring payment, from GET /api/wallet/{chain_id}/recurring. */
export interface RecurringPayment {
  schedule_id: number
  /** The token's address; the zero address for the native coin. */
  token: string
  ticker: string
  /** Null when the token's decimals can't be read: `amount_raw` is then all there is. */
  decimals: number | null
  amount_raw: string
  /** Each payment in whole units, as the server writes it ("100", "0.5"). */
  amount_text: string
  recipient: string
  /** A contact's name, "your owner address", or the shortened address. */
  recipient_name: string
  interval_secs: number
  /** Unix seconds: when the next payment falls due. */
  next_due: number
  /** Unix seconds: the last moment a payment may fall due; null for no end. */
  end_at: number | null
  /** `live` until cancelled, finished (its last payment ran) or gone (the module was removed). */
  status: 'live' | 'cancelled' | 'finished' | 'gone'
  last_tx: string | null
  last_run_at: number | null
  /** Why the last attempt couldn't go through; null once one has. */
  last_error: string | null
  /** Unix seconds: when a refused payment is tried again. */
  retry_at: number | null
  /** "100 USDC to sam every 30 days". */
  summary: string
}

/** GET /api/wallet/{chain_id}/recurring. */
export interface RecurringPayments {
  /** False for a wallet without the recurring payments module (made before it existed, or removed). */
  available: boolean
  module: string | null
  /** What each payment pays the protocol, in wei of the native coin: its fee plus the keeper's. */
  fee_per_payment_wei: string | null
  native_ticker: string
  min_interval_secs: number
  schedules: RecurringPayment[]
}

/** POST /api/wallet/recurring/confirm: like /api/wallet/tx/confirm, answering with the schedules once mined. */
export type RecurringTxConfirmResult =
  | { status: 'pending'; tx_hash: string; seen?: boolean }
  | { status: 'confirmed'; tx_hash: string; recurring: RecurringPayments }

/** One trading agent of the wallet, from GET /api/wallet/{chain_id}/agents. */
export interface Agent {
  /** The address of the key it signs its trades with. */
  address: string
  /** What the owner calls it, kept in Mitfah's database only; null when it has no name. */
  name: string | null
  /** What it may spend per period of the wallet's limit, in US dollars. */
  limit_usd: number
  /** What it has spent this period. */
  spent_usd: number
  /** What it may still spend this period, before the wallet's own limit. */
  left_usd: number
  /** Unix seconds: when it stops working. */
  valid_until: number
  /** The server's wording of valid_until. */
  expires: string
  /** One of the wallet's agents, and not expired. */
  active: boolean
}

/**
 * GET /api/wallet/{chain_id}/agents: the wallet's trading agents, read from the chain. A wallet made
 * before agents existed has no agent module: `available` is false and `note` says so.
 */
export interface Agents {
  available: boolean
  /** The wallet's agent module, or null without one. */
  module: string | null
  /** Whether the limit counts ETH/BNB. Agents can be added, and trade, only while it does. */
  native_metered: boolean | null
  max_agents: number
  max_days: number
  agents: Agent[]
  note?: string
}

/** POST /api/wallet/agents/confirm: like /api/wallet/tx/confirm, answering with the agents once mined. */
export type AgentTxConfirmResult =
  | { status: 'pending'; tx_hash: string; seen?: boolean }
  | { status: 'confirmed'; tx_hash: string; agents: Agents }

/**
 * POST /api/wallet/agents/stop: the passkey op that removes an agent, quoted and waiting for the
 * passkey (POST /api/sign/start and /finish, as a chat card is). `replaced` is how many other
 * confirmations waiting on the network it cancelled: one at a time per network.
 */
export interface AgentStop {
  quote: QuoteOffer
  replaced: number
}

/** One contract on, or worth adding to, the wallet's contract allowlist. */
export interface AllowlistEntry {
  address: string
  /** Mitfah's name for it ("USDC", "Uniswap V3 router", "sam (contact)"), or null when it has none. */
  label: string | null
}

/**
 * GET /api/wallet/{chain_id}/allowlist. While the list is on, the assistant can call only the
 * contracts on it; a plain wallet address (no code) is never blocked.
 */
export interface Allowlist {
  enabled: boolean
  /** null for a wallet created before its list could be read back: only its on/off state is known. */
  targets: AllowlistEntry[] | null
  /** Contracts the assistant uses that aren't on the list yet, in the order worth offering them. */
  suggested: AllowlistEntry[]
}

/**
 * POST /api/wallet/tx/confirm: 202 while the transaction is pending, 200 once it has mined. `seen` is
 * false while the network has never seen the hash: it may never arrive.
 */
export type OwnerTxConfirmResult =
  | { status: 'pending'; tx_hash: string; seen?: boolean }
  | { status: 'confirmed'; tx_hash: string }

/**
 * POST /api/wallet/session/confirm: like /api/wallet/tx/confirm for a device's passkey, but once
 * mined it answers with the wallet's keys as they are now.
 */
export type SessionTxConfirmResult =
  | { status: 'pending'; tx_hash: string; seen?: boolean }
  | { status: 'confirmed'; tx_hash?: string; session?: SessionBlock }

/** POST /api/transactions/deposit: a deposit from the Fund drawer, answered as OwnerTxConfirmResult. */
export type DepositConfirmResult =
  | { status: 'pending'; tx_hash: string; seen?: boolean }
  | { status: 'confirmed'; tx_hash: string }

/**
 * A token as the server read it off the chain: POST /api/tokens/custom/lookup (a preview, nothing
 * saved) and POST /api/tokens/custom (saved).
 */
export interface CustomToken {
  chain_id: number
  /** Checksummed. */
  address: string
  /** The token's own symbol, lowercased: the name the assistant uses. */
  ticker: string
  /** symbol() as the contract answered it. With `decimals`, what shows it is an ERC-20. */
  symbol: string
  name: string | null
  decimals: number
  /** The wallet's balance, as an integer string in the token's smallest unit. */
  balance_raw: string
  /**
   * True for a token Mitfah lists: it has a price, so it can count toward the spending limit, and
   * adding it puts it on the dashboard under its listed ticker.
   */
  listed: boolean
}

/**
 * A saved payee, from GET /api/contacts. The assistant can only send money to these. They belong to
 * the account, not to a network.
 */
export interface Contact {
  /** Lowercase: the name the user gives the assistant. */
  name: string
  /** Checksummed. */
  address: string
  /**
   * Whether Mitfah keeps the owner's signature over it. The wallet itself pays only signed contacts, so
   * one saved before it checked them (false) needs signing again. Absent on an ENS lookup's answer.
   */
  signed?: boolean
  /** When the signature was made (Unix seconds); null when unsigned. */
  issued_at?: number | null
}

/**
 * POST /api/contacts/prepare: the EIP-712 typed data the owner wallet signs to save a contact. The
 * name and address are as they will be stored; the nonce works once, for this contact only.
 */
/**
 * What the owner's wallet signs to save a contact (POST /api/contacts/prepare): the wallet's own
 * PayeeGuard checks this signature before paying anyone, so it is the same on every network.
 */
export interface ContactTypedData {
  domain: { name: string; version: string }
  types: { Contact: { name: string; type: string }[] }
  primaryType: 'Contact'
  message: { name: string; payee: string; issuedAt: number }
}

/** POST /api/contacts/void/confirm once mined: contacts signed at or before `voided_at` need signing again. */
export interface VoidContactsResult {
  status: 'confirmed'
  tx_hash: string
  voided_at: number
}

/** One line of the conversation, from GET /api/chat/history. Tool traffic is never included. */
export interface ChatMessage {
  role: 'user' | 'assistant'
  text: string
  /**
   * True on the two messages a conversation started afresh with: the server clears the chat after
   * each transaction and keeps only the last exchange.
   */
  carried_over?: boolean
  /** True on a quote card's button tap and its outcome: the server wrote them, so they show as plain text. */
  button?: boolean
}

/**
 * A quoted transaction waiting for a Confirm or Cancel tap, from GET /api/chat/quote. Written by
 * the server from the stored quote, never by the assistant: Confirm sends exactly this.
 */
export interface QuoteOffer {
  quote_id: string
  chain_id: number
  /** What it does, in one line. */
  action: string
  /** The fees, network and Mitfah's together, as one figure: "$0.35", or in the native coin. */
  fees: string
  /** Unix seconds: when it stops being good to confirm. */
  expires_at: number
}

/** One transaction on the account's wallets, from GET /api/transactions. */
export interface Transaction {
  id: number
  chain_id: number
  /**
   * Who sent it: the assistant (from the web chat or Telegram), a connected AI app (quoted over
   * MCP, approved by the owner's passkey), one of the wallet's trading agents (signed with its own
   * key), the owner's passkey from Controls (stopping an agent), the owner in the browser, Mitfah
   * paying one of the owner's recurring payments, someone or something outside Mitfah, as a block
   * explorer reported it, or the theft protection: a guard transaction the owner address didn't send
   * (the guardian's, or a second key's cancel or freeze sent from another wallet).
   */
  source: 'assistant' | 'app' | 'agent' | 'controls' | 'owner' | 'outside' | 'recurring' | 'guard'
  /** For an agent's trade: which agent, and what the owner calls it (null when it has no name). */
  agent?: { address: string; name: string | null }
  /** What it does, written by the server from the transaction itself. */
  action: string
  /** `dropped`: never mined, and now never will be. */
  status: 'pending' | 'confirmed' | 'failed' | 'dropped'
  /** Null only while an assistant transaction hasn't been seen on chain yet. */
  tx_hash: string | null
  /** Unix seconds: when Mitfah recorded it (for an outside row, long after it mined). */
  created_at: number
  /** Unix seconds: when its block was mined. Null until then. */
  mined_at: number | null
  /** Its group in the History tab. Null while the server doesn't know yet. */
  direction: TransactionDirection | null
}

/** The History tab's groups: the wallet only received, something left it, or nothing moved. */
export type TransactionDirection = 'in' | 'out' | 'none'

/**
 * GET /api/transactions' filters; each one given must hold. The amount, address and token must all
 * hold for one movement of a transaction, going the `direction` way when that is 'in' or 'out'.
 */
export interface TransactionFilters {
  direction?: TransactionDirection
  /** Unix seconds, inclusive. */
  since?: number
  /** Unix seconds, exclusive. */
  until?: number
  /** Whole units of whichever token moved, as typed. */
  min_amount?: string
  max_amount?: string
  /** The other side, or the token's contract. */
  address?: string
  /** A ticker, any case, on any network. */
  token?: string
}

/** GET /api/transactions/tokens: the tickers the account's transactions have moved, A-Z. */
export interface TransactionTokens {
  tokens: string[]
}

/** GET /api/transactions: a page, newest first. `next_before` asks for the page after it. */
export interface TransactionPage {
  transactions: Transaction[]
  /** An opaque cursor ("<time>-<id>"). */
  next_before: string | null
  /** The first page only: a search for activity outside Mitfah is running, so read again soon. */
  syncing: boolean
}

/** An AI app on the server's known list, as the Allow page and Controls name it. */
export interface KnownApp {
  /** 'claude', 'claude-code' or 'chatgpt'. */
  key: string
  name: string
  /** The app's own web address, e.g. claude.ai. */
  site: string
}

/** GET /api/oauth/requests/{id}: an app asking to connect to the account. */
export interface ConnectRequest {
  id: string
  app: KnownApp
  /** Unix seconds: the request can't be answered after this. */
  expires_at: number
}

/** POST /api/oauth/requests/{id}/approve or /deny: where to send the browser next (the app). */
export interface ConnectAnswer {
  redirect_to: string
}

/** What a connection may do: read the account only, or read it and prepare transactions. */
export type ConnectionAccess = 'read' | 'prepare'

/**
 * One entry of GET /api/connections: an AI app connected to the account, or a personal access token
 * the user made. A token's `app.name` is the name the user gave it.
 */
export interface ConnectedApp {
  id: number
  kind: 'app' | 'token'
  app: KnownApp
  access: ConnectionAccess
  /** Unix seconds. */
  created_at: number
  /** Unix seconds; null until the app first uses the connection. */
  last_used_at: number | null
  /** Unix seconds: when a token stops working. Null for an app. */
  expires_at: number | null
}

/** How long a personal access token may last, in days. */
export type TokenDays = 7 | 30 | 90

/** POST /api/tokens: a new personal access token. `token` is shown this once. */
export interface CreatedToken {
  id: number
  token: string
  name: string
  access: ConnectionAccess
  /** Unix seconds. */
  expires_at: number
}

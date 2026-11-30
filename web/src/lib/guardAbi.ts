import { parseAbi } from 'viem'

/**
 * The parts of OwnerGuard (src/OwnerGuard.sol) the browser calls itself: the reads the /guard page
 * shows, and the guardian's own cancel, freeze and recovery, which need no signature but the
 * guardian wallet's own.
 */
export const GUARD_ABI = parseAbi([
  'struct Protection { address guardian; uint32 waitSeconds; uint16 noWaitBps; bool frozen; uint40 epoch; }',
  'struct Entry { address account; uint48 readyAt; }',
  'function protectionOf(address account) view returns (Protection)',
  'function entryOf(bytes32 id) view returns (Entry)',
  'function turnOffAt(address account) view returns (uint48)',
  'function cancel(bytes32 id)',
  'function freeze(address account)',
  'function recover(address account, address newOwner, uint48 deadline, bytes passkeySignature)',
  'error OwnerGuard_Off(address account)',
  'error OwnerGuard_NotGuardian(address account, address caller)',
  'error OwnerGuard_UnknownEntry(bytes32 id)',
  'error OwnerGuard_InvalidApproval(address account)',
  'error OwnerGuard_SignatureExpired(uint48 deadline)',
  'error OwnerGuard_InvalidNewOwner(address newOwner)',
])

/** The wallet's own reads the /guard page needs: its guard, and who owns it. */
export const WALLET_ABI = parseAbi([
  'function OWNER_GUARD() view returns (address)',
  'function owner() view returns (address)',
])

import { useQuery, type UseQueryResult } from '@tanstack/react-query'
import { fetchGuard, fetchSignOptions } from '../api/guard'
import type { GuardSignRequest, SignOptions } from '../api/types'

export const guardKey = (chainId: number) => ['guard', chainId] as const

/**
 * The wallet's theft protection on `chainId`: its settings, the changes waiting, the latest events.
 * Read once a minute, so a waiting change's Ready shows without a reload. Null with no wallet there.
 */
export function useGuard(chainId: number, enabled = true) {
  return useQuery({
    queryKey: guardKey(chainId),
    queryFn: ({ signal }) => fetchGuard(chainId, signal),
    enabled,
    staleTime: 15_000,
    refetchInterval: 60_000,
  })
}

/**
 * What a second key signs is fetched again this often. The server gives each signature half an hour,
 * so whatever is shown always has ten minutes left.
 */
const SIGN_OPTIONS_FRESH_MS = 20 * 60_000
/** Less than this left before its deadline, and sign options are fetched again before use. */
const DEADLINE_MARGIN_SECS = 120

/**
 * What a second key signs for `request` (null: nothing yet), fetched before the tap that signs it:
 * a passkey's prompt has to open inside the tap, with its challenge already here.
 */
export function useSignOptions(chainId: number, request: GuardSignRequest | null) {
  return useQuery({
    queryKey: ['guard-sign', chainId, request],
    queryFn: ({ signal }) => fetchSignOptions(chainId, request!, signal),
    enabled: request !== null,
    staleTime: SIGN_OPTIONS_FRESH_MS,
    refetchInterval: SIGN_OPTIONS_FRESH_MS,
    gcTime: 0,
    retry: false,
  })
}

/**
 * The sign options to tap with now, or null when there are none yet or their deadline is close (a
 * tab left asleep): they are then fetched again, ready for the next tap.
 */
export function freshSignOptions(query: UseQueryResult<SignOptions>): SignOptions | null {
  const options = query.data
  if (!options || query.isFetching) return null
  if (options.deadline - Date.now() / 1000 < DEADLINE_MARGIN_SECS) {
    void query.refetch()
    return null
  }
  return options
}

import type { ComponentProps, ReactNode } from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render } from '@testing-library/react'
import { createMemoryRouter, type RouteObject } from 'react-router'
import { RouterProvider } from 'react-router/dom'
import { createConfig, http, WagmiProvider } from 'wagmi'
import { anvil, arbitrum, base, bsc, mainnet, sepolia } from 'wagmi/chains'
import { mock, type MockParameters } from 'wagmi/connectors/mock'
import { AuthProvider } from '../auth/AuthProvider'
import { ChainProvider } from '../chain/ChainProvider'
import { ThemeProvider } from '../theme/ThemeProvider'
import { SUPPORTED_CHAINS } from '../wallet/chains'

/** A JSON Response, as fetch would resolve it. */
export function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { 'Content-Type': 'application/json' },
  })
}

export const TOKEN = {
  access_token: 'token-1',
  token_type: 'bearer' as const,
  expires_in: 900,
  user_id: 7,
}

/** The address the mock wallet connects as, unless a test names another. */
export const WALLET = '0x1111111111111111111111111111111111111111'

/** The signed-in account. Accounts sign in with their wallet, so it is the mock wallet's address. */
export const ME = {
  user_id: 7,
  owner_addr: WALLET,
  telegram_linked: false,
  telegram_bot: null as string | null,
  wallet_chains: [] as number[],
}

/**
 * The app's wagmi setup with a mock wallet in place of browser wallets. The mock starts on the
 * first chain (Sepolia), answers eth_chainId itself, and sends everything else — signatures
 * (as eth_sign) and transactions — to that chain's public RPC URL over fetch, so a test's fetch
 * stub answers them with `answerRpc`. Nothing is persisted between tests.
 */
export function makeWagmiConfig(features?: MockParameters['features'], account: `0x${string}` = WALLET) {
  return createConfig({
    chains: SUPPORTED_CHAINS,
    connectors: [mock({ accounts: [account], features })],
    transports: {
      [sepolia.id]: http(),
      [mainnet.id]: http(),
      [bsc.id]: http(),
      [arbitrum.id]: http(),
      [base.id]: http(),
      [anvil.id]: http(),
    },
    storage: null,
    multiInjectedProviderDiscovery: false,
  })
}

type RpcHandlers = Record<string, (params: unknown[]) => unknown>
interface RpcRequest {
  id: number
  method: string
  params?: unknown[]
}

/** True for a request to a chain's RPC rather than to the app's API. */
export function isRpc(url: string) {
  return !url.startsWith('/api/')
}

/** Thrown from an RPC handler to answer with a JSON-RPC error, e.g. 4001 for "user rejected". */
export class RpcError {
  readonly code: number
  readonly message: string

  constructor(code: number, message: string) {
    this.code = code
    this.message = message
  }
}

/**
 * Answers a JSON-RPC request from `handlers`; a method with no handler, or a handler that throws an
 * `RpcError`, is an error response.
 */
export function answerRpc(init: RequestInit | undefined, handlers: RpcHandlers) {
  const body = JSON.parse(String(init?.body)) as RpcRequest | RpcRequest[]
  const answer = ({ id, method, params = [] }: RpcRequest) => {
    if (!(method in handlers)) {
      return { jsonrpc: '2.0', id, error: { code: -32601, message: `No test handler for ${method}` } }
    }
    try {
      return { jsonrpc: '2.0', id, result: handlers[method](params) }
    } catch (error) {
      if (!(error instanceof RpcError)) throw error
      return { jsonrpc: '2.0', id, error: { code: error.code, message: error.message } }
    }
  }
  return json(200, Array.isArray(body) ? body.map(answer) : answer(body))
}

export function Providers({
  children,
  wagmiConfig,
}: {
  children: ReactNode
  wagmiConfig: ReturnType<typeof makeWagmiConfig>
}) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return (
    <ThemeProvider>
      <QueryClientProvider client={client}>
        {/* The app registers its own config type (wallet/config.ts); this one differs only in its connector. */}
        <WagmiProvider config={wagmiConfig as unknown as ComponentProps<typeof WagmiProvider>['config']}>
          <AuthProvider>
            <ChainProvider>{children}</ChainProvider>
          </AuthProvider>
        </WagmiProvider>
      </QueryClientProvider>
    </ThemeProvider>
  )
}

interface MaybeLazyRoute {
  lazy?: () => Promise<object>
  children?: MaybeLazyRoute[]
}

/**
 * Loads every `lazy` route in place. The app fetches its signed-in pages on demand (routes.tsx);
 * a test wants them all there on the first render, and the import has to happen from the test's
 * own module graph so that its `vi.mock` calls still apply.
 */
async function loadLazyRoutes(routes: MaybeLazyRoute[]) {
  for (const route of routes) {
    if (route.lazy) {
      Object.assign(route, await route.lazy())
      delete route.lazy
    }
    if (route.children) await loadLazyRoutes(route.children)
  }
}

/** Mounts `routes` at `path` with every app-level provider, and returns the router for assertions. */
export async function renderRoutes(
  routes: RouteObject[],
  path: string,
  { wagmiConfig = makeWagmiConfig() }: { wagmiConfig?: ReturnType<typeof makeWagmiConfig> } = {},
) {
  await loadLazyRoutes(routes as MaybeLazyRoute[])
  const router = createMemoryRouter(routes, { initialEntries: [path] })
  render(
    <Providers wagmiConfig={wagmiConfig}>
      <RouterProvider router={router} />
    </Providers>,
  )
  return router
}

export function setViewportWidth(width: number) {
  Object.defineProperty(window, 'innerWidth', { configurable: true, value: width })
}

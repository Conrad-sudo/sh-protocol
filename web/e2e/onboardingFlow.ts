import { expect, type Locator, type Page } from '@playwright/test'
import { FAKE_WALLET_NAME } from './fakeWallet.ts'

export const STEPS = {
  connect: 'Connect the wallet you signed in with',
  network: 'Where should your wallet live?',
  limits: 'How much may the assistant spend?',
  fund: 'Prefund your Mitfah smart wallet',
  // "Your passkey" when this device already has one.
  passkey: /^(Create your passkey|Your passkey)$/,
  protection: 'Protect your owner key',
  review: 'Check the details',
} as const

export type StepName = keyof typeof STEPS

export interface WalkOptions {
  /** Network tile to pick; the default is whatever the page preselects. */
  network?: RegExp
  /** Changes the limits step's form before continuing. */
  editLimits?: (step: Locator) => Promise<void>
  /** Runs once each step is showing, before anything is clicked (screenshots, layout checks). */
  onStep?: (name: StepName, step: Locator) => Promise<void>
  /**
   * The passkey step: make one with this device name (the page needs a passkey authenticator, see
   * addPasskeyAuthenticator), use the one this device already has, or skip it (the default).
   */
  passkey?: { deviceName: string } | 'existing' | 'skip'
  /** Changes the theft-protection step before continuing; left alone, protection stays off. */
  editProtection?: (step: Locator) => Promise<void>
}

/**
 * Walks /onboarding from "Connect wallet" to "Create wallet" with the fake wallet, then stops: the
 * caller decides what a finished deploy should look like. The account must already sign in as the
 * fake wallet's address; signing in proved it, so there is no verify step.
 */
export const TOKEN_PICKER = 'Tokens that count toward the limit'

/**
 * Ticks "Count ETH toward a spending limit" on the limits step, which brings the limit and period
 * fields. Nothing counts until this or a token is ticked, and the step can then be passed with no limit.
 */
export async function countNative(step: Locator) {
  await step.getByText(/^Count \w+ toward a spending limit$/).click()
  await expect(step.getByLabel('Spending limit', { exact: true })).toBeVisible()
}

/** The open list covers Continue, so a person shuts it first: a click or tap anywhere else does. */
export async function closeTokenPicker(page: Page) {
  await page.mouse.click(5, 5)
  await expect(page.getByRole('listbox')).toBeHidden()
}

export async function walkOnboarding(
  page: Page,
  { network, editLimits, onStep, passkey = 'skip', editProtection }: WalkOptions = {},
) {
  const step = async (name: StepName) => {
    const region = page.getByRole('region', { name: STEPS[name] })
    await expect(region).toBeVisible()
    await onStep?.(name, region)
    return region
  }
  const next = (region: Locator) => region.getByRole('button', { name: 'Continue' }).click()

  // Still connected from signing in, the wallet goes straight to the network; otherwise it is asked for.
  const connect = page.getByRole('region', { name: STEPS.connect })
  await expect(connect.or(page.getByRole('region', { name: STEPS.network }))).toBeVisible()
  if (await connect.isVisible()) {
    await onStep?.('connect', connect)
    await connect.getByRole('button', { name: 'Connect wallet' }).click()
    await page.getByRole('dialog').getByRole('button', { name: FAKE_WALLET_NAME }).click()
  }

  const networkStep = await step('network')
  if (network) await networkStep.getByText(network).click()
  await next(networkStep)

  const limits = await step('limits')
  // The token list loads separately; Continue stays disabled until it has.
  await expect(limits.getByRole('combobox', { name: TOKEN_PICKER })).toBeVisible()
  await editLimits?.(limits)
  await next(limits)

  await next(await step('fund'))

  const passkeyStep = await step('passkey')
  if (passkey === 'skip') await passkeyStep.getByRole('button', { name: 'Skip for now' }).click()
  else if (passkey === 'existing') await next(passkeyStep)
  else {
    await passkeyStep.getByLabel('Name for this device').fill(passkey.deviceName)
    await passkeyStep.getByRole('button', { name: 'Create passkey' }).click()
  }

  const protection = await step('protection')
  await editProtection?.(protection)
  await next(protection)

  const review = await step('review')
  await review.getByRole('button', { name: 'Create wallet' }).click()
}

import { CONTACT_EMAIL, LegalPage } from './LegalPage'

/** DRAFT privacy policy. Every item below matches what the app actually stores (app/db/). */
export function PrivacyPage() {
  return (
    <LegalPage
      title="Privacy Policy"
      description="What Mitfah stores about you and why, what stays in your browser, who else sees your data, how long it is kept and your choices."
      path="/privacy"
      updated="1 December 2026"
    >
      <p>
        This policy explains what Mitfah stores about you, why, and who else sees it. Mitfah is an AI assistant that
        operates a smart contract wallet you own, within limits you set.
      </p>

      <h2>What we store</h2>
      <ul>
        <li>
          <strong>Account:</strong> the address of the browser wallet you sign in with, which also owns your Mitfah
          smart wallets, and the address of each Mitfah smart wallet you created, per network. We don't ask for your
          name, email address or a password.
        </li>
        <li>
          <strong>Passkeys:</strong> the passkeys you use to approve the assistant's transactions. The private key stays
          on your device, or in your password manager if it syncs passkeys. We keep only the public key, the device
          name and when you made it, so we can check your approvals.
        </li>
        <li>
          <strong>Contacts:</strong> the names and addresses you save as people the assistant may pay. Your wallet signs
          each one you add; we check the signature and don't keep it.
        </li>
        <li>
          <strong>Chat history:</strong> your messages to the assistant and its replies, including the tools it used and
          their results, kept per wallet so the conversation can continue. It is cleared after each transaction, keeping
          only the last message and reply, and you can delete it at any time.
        </li>
        <li>
          <strong>Approval requests:</strong> each transaction the assistant asks you to approve with a passkey — what
          it would do, the network, and whether it was sent or cancelled — so the approval page can show it to you and
          send it once you approve.
        </li>
        <li>
          <strong>Transaction history:</strong> each transaction made through Mitfah — its hash, what it did, the
          network and when — so you can look back at it. It is kept when you clear the chat; the same details are
          public on the blockchain anyway.
        </li>
        <li>
          <strong>Telegram:</strong> if you link Telegram, the numeric ID of that chat, so we can send you alerts there,
          and the network you last chose in it.
        </li>
        <li>
          <strong>Feedback:</strong> if you sent notes with the Telegram bot's former /feedback command, those notes and
          the network you were on, so the team can read them. The bot no longer takes feedback.
        </li>
        <li>
          <strong>Sign-in sessions:</strong> a fingerprint (hash) of each session token, so we can sign you out and
          detect a stolen token. A session lasts up to 30 days.
        </li>
        <li>
          <strong>Server logs:</strong> technical records such as IP addresses and request times, used to run and
          protect the service.
        </li>
      </ul>
      <p>We never have the key to your owner wallet, and we don't sell your data.</p>

      <h2>In your browser</h2>
      <p>
        We set one cookie, which keeps you signed in. It can't be read by page scripts and is only sent to our sign-in
        service. Your browser also remembers your theme, the network you last chose, and any transaction still waiting
        for confirmation. We use no advertising or analytics cookies.
      </p>

      <h2>Who else sees your data</h2>
      <ul>
        <li>
          <strong>DeepSeek</strong> runs the AI model. Your chat messages, and the wallet details the assistant needs to
          answer, are sent to it to produce each reply. DeepSeek is a company based in China and stores the data it
          receives there, where data protection laws may differ from those where you live.
        </li>
        <li>
          <strong>Blockchain networks.</strong> Every transaction your wallet makes is public and permanent. Anyone can
          see your wallet's address, balances and payments. We send transactions and read balances through
          blockchain node providers.
        </li>
        <li>
          <strong>Telegram</strong>, only if you link it. The alerts we send you, the commands you send the bot and its
          answers (such as your balances, history and contacts) pass through Telegram.
        </li>
        <li>
          <strong>WalletConnect</strong>, only if you connect a wallet with it.
        </li>
        <li>Hosting and infrastructure providers that run the service for us.</li>
        <li>Authorities, when the law requires it.</li>
      </ul>

      <h2>How long we keep it</h2>
      <p>
        We keep your account data while your account exists. Expired sign-in sessions and one-time codes are useless
        after they expire. Blockchain records can't be deleted by anyone.
      </p>

      <h2>Your choices</h2>
      <ul>
        <li>You can remove contacts, delete your chat history and unlink Telegram at any time in the app.</li>
        <li>
          To get a copy of your data, correct it, or delete your account, write to {CONTACT_EMAIL}. Deleting your account
          doesn't delete your Mitfah smart wallet or its funds: they stay yours, and you can still withdraw them with your
          owner wallet.
        </li>
        <li>Depending on where you live, you may have further rights, such as complaining to a data protection authority.</li>
      </ul>

      <h2>Changes</h2>
      <p>If this policy changes in a way that matters, we'll tell you in the app before it takes effect.</p>

      <h2>Contact</h2>
      <p>Questions about privacy: {CONTACT_EMAIL}.</p>
    </LegalPage>
  )
}

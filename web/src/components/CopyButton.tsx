import CopyIcon from '@rsuite/icons/Copy'
import { Button, IconButton, Message, Tooltip, useToaster, Whisper } from 'rsuite'

interface CopyButtonProps {
  value: string
  /** What is being copied, for the button's label and the confirmation. */
  label: string
  /** Called once the value is on the clipboard (not when copying fails). */
  onCopied?: () => void
  /** Shown on the button, for a copy that is an action of its own; without it the button is an icon. */
  text?: string
}

export function CopyButton({ value, label, onCopied, text }: CopyButtonProps) {
  const toaster = useToaster()

  const copy = async () => {
    let copied = true
    try {
      await navigator.clipboard.writeText(value)
    } catch {
      copied = false // No clipboard permission (or an insecure context).
    }
    if (copied) onCopied?.()
    toaster.push(
      <Message type={copied ? 'success' : 'error'} showIcon closable>
        {copied ? `${label} copied` : `Couldn't copy the ${label.toLowerCase()}`}
      </Message>,
      { placement: 'topCenter', duration: 2500 },
    )
  }

  if (text) {
    return (
      // A plate, not an outline: an outline's label is too faint on a dark dialog.
      <Button size="sm" startIcon={<CopyIcon />} onClick={copy}>
        {text}
      </Button>
    )
  }
  return (
    <Whisper placement="top" speaker={<Tooltip>Copy</Tooltip>}>
      <IconButton appearance="subtle" size="sm" icon={<CopyIcon />} aria-label={`Copy ${label.toLowerCase()}`} onClick={copy} />
    </Whisper>
  )
}

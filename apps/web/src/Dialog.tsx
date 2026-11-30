import { X } from 'lucide-react'
import { useEffect, useRef } from 'react'
import type { ReactNode } from 'react'

export function Dialog({
  title, id, children, onClose, busy = false, className = '',
}: { title: string; id: string; children: ReactNode; onClose: () => void; busy?: boolean; className?: string }) {
  const ref = useRef<HTMLDialogElement>(null)
  useEffect(() => {
    const dialog = ref.current
    dialog?.showModal()
    return () => dialog?.close()
  }, [])
  return (
    <dialog
      ref={ref}
      className={`modal-dialog ${className}`}
      aria-labelledby={id}
      onCancel={(event) => {
        event.preventDefault()
        if (!busy) onClose()
      }}
    >
      <div className="modal-header">
        <h2 id={id}>{title}</h2>
        <button type="button" className="icon-button" onClick={onClose} disabled={busy} aria-label="关闭窗口"><X size={20} /></button>
      </div>
      <div className="modal-content">{children}</div>
    </dialog>
  )
}

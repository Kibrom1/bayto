import { render, screen } from '@testing-library/react'
import { afterEach, expect, it } from 'vitest'
import { ConfirmDialog, Modal } from './Dialog'

const proto = HTMLDialogElement.prototype as { showModal?: () => void }
const original = proto.showModal
afterEach(() => { proto.showModal = original })

/** What Chrome does: a scrolling body counts as focusable, so it gets the focus before the first field. */
function chromeLikeShowModal(this: HTMLDialogElement) {
  this.setAttribute('open', '')
  const body = this.querySelector<HTMLElement>('.modal-body')!
  body.tabIndex = 0
  body.focus()
}

it('starts in the first field, even when the dialog body can scroll', () => {
  proto.showModal = chromeLikeShowModal
  render(<Modal label="New task" onClose={() => {}}><div className="modal-body"><label>Title<input /></label></div></Modal>)
  expect(screen.getByLabelText('Title')).toHaveFocus()
})

it('starts a confirmation on the safe button', () => {
  proto.showModal = chromeLikeShowModal
  render(<ConfirmDialog title="Delete?" message="Gone for good." confirmLabel="Delete" cancelLabel="Keep it" danger onConfirm={() => {}} onCancel={() => {}} />)
  expect(screen.getByRole('button', { name: 'Keep it' })).toHaveFocus()
})

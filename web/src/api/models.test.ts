import { describe, expect, it } from 'vitest'
import { buildModels, claudeOnly, modelOptionText, type ModelInfo, modelLabel } from './models'

const base = { tier: 'small', usd_per_turn: 0, default: false }
const claude: ModelInfo = { ...base, id: 'claude-haiku-5-5', label: 'Haiku 5.5', provider: 'anthropic', provider_label: 'Anthropic', ready: true }
const gw = (over: Partial<ModelInfo> = {}): ModelInfo => ({ ...base, id: 'gateway/qwen3', label: 'Qwen3', provider: 'gateway', provider_label: 'Gateway', ready: true, needs: null, ...over })

describe('gateway models in the picker', () => {
  it('are named by their provider like the others', () => {
    expect(modelOptionText(claude)).toBe('Haiku 5.5')
    expect(modelOptionText(gw())).toBe('Qwen3 (Gateway)')
  })
  it('say what to set when the gateway is not ready', () => {
    expect(modelOptionText(gw({ ready: false, needs: 'BAYTO_GATEWAY_URL' }))).toBe('Qwen3 (Gateway) — set BAYTO_GATEWAY_URL first')
  })
  it('are left out of the Build and final write-up pickers', () => {
    expect(claudeOnly([claude, gw()]).map((m) => m.id)).toEqual(['claude-haiku-5-5'])
  })
  it('reach the Build picker only when the server says build_ok, and other providers never do', () => {
    const openai: ModelInfo = { ...base, id: 'openai/gpt-x', label: 'GPT X', provider: 'openai', ready: true, build_ok: true }
    expect(buildModels([claude, gw(), openai]).map((m) => m.id)).toEqual(['claude-haiku-5-5'])
    expect(buildModels([claude, gw({ build_ok: false })]).map((m) => m.id)).toEqual(['claude-haiku-5-5'])
    expect(buildModels([claude, gw({ build_ok: true }), openai]).map((m) => m.id)).toEqual(['claude-haiku-5-5', 'gateway/qwen3'])
    expect(claudeOnly([claude, gw({ build_ok: true })]).map((m) => m.id)).toEqual(['claude-haiku-5-5'])  // the write-up stays Claude-only
  })
})

describe('modelLabel', () => {
  it('names a Claude model the catalogue no longer offers, and leaves other ids alone', () => {
    const c = { models: [{ id: 'claude-sonnet-5-5', label: 'Sonnet 5.5', tier: 'standard', usd_per_turn: 0.5, default: true }], default: 'claude-sonnet-5-5' }
    expect(modelLabel(c, 'claude-sonnet-5-5')).toBe('Sonnet 5.5')
    expect(modelLabel(c, 'claude-sonnet-5')).toBe('Sonnet 5')
    expect(modelLabel(null, 'claude-opus-4-1')).toBe('Opus 4.1')
    expect(modelLabel(c, 'openai/gpt-4o-mini')).toBe('openai/gpt-4o-mini')
  })
})

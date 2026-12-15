export type DsModelSource = string

declare module 'claude-code' {
  interface PluginState {
    'ds-model': { model: string; source: DsModelSource }
  }
}

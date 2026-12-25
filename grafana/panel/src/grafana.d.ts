// The parts of Grafana that the panel uses. Its real types need hundreds of packages.
declare module '@grafana/data' {
  import type { ComponentType } from 'react';
  import type { FrameLike } from './model.ts';

  export interface PanelProps<T> {
    data: {
      state: string;
      series: FrameLike[];
      request?: { targets: Array<{ datasource?: { uid?: string } | null }> };
    };
    width: number;
    height: number;
    options: T;
    timeZone: string;
    replaceVariables(text: string): string;
  }
  export class PanelPlugin<T> {
    constructor(panel: ComponentType<PanelProps<T>>);
    setPanelOptions(
      build: (builder: {
        addBooleanSwitch(option: { path: keyof T; name: string; description?: string; defaultValue: boolean }): void;
      }) => void
    ): this;
  }
  export interface GrafanaTheme2 {
    isDark: boolean;
    colors: {
      background: { primary: string; secondary: string };
      border: { weak: string; medium: string };
      text: { primary: string; secondary: string };
      error: { text: string };
      action: { hover: string };
    };
    typography: { fontFamilyMonospace: string };
  }
  export function dateTimeFormat(ms: number, options: { format: string; timeZone: string }): string;
}
declare module '@grafana/runtime' {
  export function getBackendSrv(): {
    get(url: string, params?: object, requestId?: string, options?: { showErrorAlert: boolean }): Promise<unknown>;
  };
}
declare module '@grafana/ui' {
  import type { GrafanaTheme2 } from '@grafana/data';
  export function useTheme2(): GrafanaTheme2;
}

import { PanelPlugin } from '@grafana/data';
import { TimelinePanel, type Options } from './TimelinePanel.tsx';

export const plugin = new PanelPlugin<Options>(TimelinePanel).setPanelOptions((builder) => {
  builder.addBooleanSwitch({ path: 'newestFirst', name: 'Newest first', defaultValue: true });
});

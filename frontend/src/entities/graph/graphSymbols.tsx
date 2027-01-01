import { memo } from 'react';
import { Flex, Typography, theme } from 'antd';
import type { NodeDisplay, EdgeVisualKind } from './model';

type Token = ReturnType<typeof theme.useToken>['token'];
type Kind = EdgeVisualKind | 'allowed';

/** Share the node palette between the graph and its key. */
export function nodeStyle(color: NodeDisplay['color'], t: Token) {
  const [fill, stroke = fill, strokeDasharray] = {
    processing: [t.colorPrimary],
    warning: [t.colorWarning],
    cyan: [t.colorInfo],
    default: [t.colorTextTertiary, t.colorTextSecondary],
    stopped: [t.colorBgLayout, t.colorTextQuaternary, '3 2'],
    outside: [t.colorBgContainer, t.colorTextTertiary],
  }[color];
  return { fill, stroke, strokeDasharray };
}

/** Share line colours, dashes and the recent-traffic pulse with the legend. */
export function lineStyle(kind: Kind, t: Token, pulse = false) {
  return {
    stroke: {
      normal: t.colorTextTertiary,
      allowed: t.colorBorder,
      open: t.colorError,
      overdue: t.colorError,
      disallowed: t.colorWarning,
    }[kind],
    strokeDasharray: kind === 'overdue' ? '8 4' : kind === 'disallowed' ? '2 4' : undefined,
    strokeLinecap: kind === 'disallowed' ? ('round' as const) : undefined,
    className: pulse ? 'flotilla-graph-pulse' : undefined,
  };
}

/** Draw the selection halo and a larger invisible hit area behind the line. */
export function LinkPath({
  d,
  width,
  primary,
  kind,
  recent,
}: {
  d: string;
  width: number;
  primary?: string;
  kind: Kind;
  recent?: boolean;
}) {
  const { token } = theme.useToken();
  const style = lineStyle(kind, token, recent);
  const pair = kind === 'allowed';
  const arrow = primary && kind === 'normal' ? 'selected' : kind;
  return (
    <>
      <path d={d} stroke="transparent" strokeWidth={pair ? 14 : 16} />
      {primary && (
        <path d={d} stroke={primary} strokeOpacity={0.35} strokeWidth={pair ? 7 : width + 6} />
      )}
      <path
        d={d}
        {...style}
        stroke={pair && primary ? primary : style.stroke}
        strokeWidth={width}
        markerEnd={pair ? undefined : `url(#flotilla-arrow-${arrow})`}
      />
    </>
  );
}

/** Render a centred star or owed-message badge. */
export function Badge({
  text,
  overdue,
  selected,
}: {
  text: string;
  overdue?: boolean;
  selected?: boolean;
}) {
  const { token: t } = theme.useToken();
  const star = overdue === undefined;
  const w = star ? 28 : Math.max(20, 10 + text.length * 7);
  const r = star ? 12 : 9;
  return (
    <>
      {selected && (
        <rect
          x={-17}
          y={-15}
          width={34}
          height={30}
          rx={15}
          fill="none"
          stroke={t.colorPrimary}
          strokeWidth={2}
        />
      )}
      <rect
        x={-w / 2}
        y={-r}
        width={w}
        height={r * 2}
        rx={r}
        fill={star ? t.colorPrimary : overdue ? t.colorError : t.colorBgElevated}
        stroke={star || overdue ? t.colorBgContainer : t.colorError}
        strokeWidth={1.5}
      />
      <text
        y={0.5}
        textAnchor="middle"
        fontSize={12}
        fontWeight={700}
        fill={star || overdue ? t.colorTextLightSolid : t.colorErrorText}
      >
        {text}
      </text>
    </>
  );
}

const lines: [Kind, string, boolean?][] = [
  ['allowed', 'Allowed pair'],
  ['normal', 'Messages (width = count)'],
  ['normal', 'Last 5 min (pulses)', true],
  ['open', 'Open (red, N open)'],
  ['overdue', 'Overdue (red dashed)'],
  ['disallowed', 'Outside graph.json (dotted)'],
];
const states: [NodeDisplay['color'], string, boolean?][] = [
  ['processing', 'Busy'],
  ['warning', 'Waiting'],
  ['default', 'Idle'],
  ['stopped', 'Stopped'],
  ['outside', 'Outside flotilla'],
  ['processing', '↔* everyone', true],
];

/** Show the same edge and session styles as the diagram. */
export const GraphLegend = memo(function GraphLegend() {
  const { token } = theme.useToken();
  return (
    <Flex wrap gap="6px 16px" align="center">
      {lines.map(([kind, label, pulse]) => {
        const style = lineStyle(kind, token, pulse);
        return (
          <Flex key={label} align="center" gap={6}>
            <svg width={26} height={12} aria-hidden>
              <path
                d={kind === 'allowed' ? 'M1 6H25' : 'M1 6H21'}
                {...style}
                strokeWidth={kind === 'overdue' ? 3.5 : kind === 'allowed' ? 2 : 2.5}
              />
              {kind !== 'allowed' && <path d="M17 3L24 6L17 9Z" fill={style.stroke} />}
            </svg>
            <Typography.Text type="secondary">{label}</Typography.Text>
          </Flex>
        );
      })}
      {states.map(([color, label, star]) => (
        <Flex key={label} align="center" gap={6}>
          <svg width={16} height={16} viewBox="-8 -8 16 16" aria-hidden>
            {star && (
              <circle
                r={6.5}
                fill="none"
                stroke={token.colorPrimaryBorder}
                strokeDasharray="2 1.5"
              />
            )}
            <circle r={4.5} {...nodeStyle(color, token)} strokeWidth={1.5} />
          </svg>
          <Typography.Text type="secondary">{label}</Typography.Text>
        </Flex>
      ))}
    </Flex>
  );
});

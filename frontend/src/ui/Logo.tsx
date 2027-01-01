/**
 * The logo's colours: the carrier (the manager's gold mark, its island) and a worker on the dashed
 * line it speaks over, for the light and the dark theme (spec DK1), as in `public/favicon.svg`
 * (the same small carrier) and `public/logo.svg` (the full one).
 */
const COLORS = {
  light: { sea: '#1f5f8b', sea2: '#3f8fc4', foam: '#9cc9e6', flag: '#e0a43a' },
  dark: { sea: '#5aa9dd', sea2: '#7cc0ea', foam: '#2f5f80', flag: '#f0b955' },
};

/** The small carrier as an inline SVG, `size` px square; decorative next to the name. */
export function Logo({ size = 26, dark = false }: { size?: number; dark?: boolean }) {
  const colors = COLORS[dark ? 'dark' : 'light'];
  return (
    <svg width={size} height={size} viewBox="0 0 64 64" aria-hidden="true" focusable="false">
      <path d="M4 38 H60 L53 50 H13 Z" fill={colors.sea} />
      <path d="M38 38 V24 H48 V38 Z" fill={colors.sea2} />
      <circle cx={43} cy={15} r={7} fill={colors.flag} />
      <path
        d="M37 18 L19 31"
        stroke={colors.foam}
        strokeWidth={3.5}
        strokeLinecap="round"
        strokeDasharray="3 3"
      />
      <circle cx={16} cy={33} r={5} fill={colors.sea2} />
    </svg>
  );
}

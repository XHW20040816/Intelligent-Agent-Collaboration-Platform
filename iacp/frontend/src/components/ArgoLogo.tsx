interface ArgoMarkProps {
  size?: number;
  className?: string;
}

/**
 * ARGO 主标 A · 五十桨之舟
 * 船体 + 方帆 + 四桨 + 桅顶金羊毛
 */
export default function ArgoMark({ size = 32, className }: ArgoMarkProps) {
  const stroke = size >= 96 ? 2.4 : size >= 48 ? 3.2 : 4.4;
  const oar = stroke * 0.85;

  return (
    <svg
      viewBox="0 0 100 100"
      width={size}
      height={size}
      fill="none"
      className={className}
      role="img"
      aria-label="ARGO"
    >
      <path
        d="M16 62 C30 72 70 72 84 62"
        stroke="currentColor"
        strokeWidth={stroke}
        strokeLinecap="round"
      />
      <path
        d="M16 62 C12 58 11 53 14 50"
        stroke="currentColor"
        strokeWidth={stroke}
        strokeLinecap="round"
      />
      <path
        d="M84 62 C88 58 89 53 86 50"
        stroke="currentColor"
        strokeWidth={stroke}
        strokeLinecap="round"
      />
      <path d="M50 20 V62" stroke="currentColor" strokeWidth={stroke} strokeLinecap="round" />
      <path
        d="M36 30 C33 40 33 48 36 56 H64 C67 48 67 40 64 30 Z"
        stroke="currentColor"
        strokeWidth={stroke}
        strokeLinejoin="round"
      />
      <path d="M30 69 L22 79" stroke="currentColor" strokeWidth={oar} strokeLinecap="round" />
      <path d="M38 70 L32 81" stroke="currentColor" strokeWidth={oar} strokeLinecap="round" />
      <path d="M70 69 L78 79" stroke="currentColor" strokeWidth={oar} strokeLinecap="round" />
      <path d="M62 70 L68 81" stroke="currentColor" strokeWidth={oar} strokeLinecap="round" />
      <circle cx="50" cy="20" r={size >= 48 ? 2.4 : 4} fill="#a9825f" />
    </svg>
  );
}

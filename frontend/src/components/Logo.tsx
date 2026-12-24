interface Props {
  className?: string
  title?: string
}

export function Logo({ className, title = 'Логотип' }: Props) {
  return (
    <svg className={className} viewBox="0 0 32 32" fill="none" role="img" aria-label={title}>
      <rect x="5" y="14" width="22" height="13" rx="2.5" fill="currentColor" />
      <rect x="12" y="18" width="8" height="2" rx="1" fill="currentColor" opacity="0.25" />
      <g transform="rotate(-8 16 9)">
        <rect x="11" y="3" width="10" height="12" rx="1.5" fill="#fff" />
        <path d="M13.5 8.5l2 2 3.5-4" stroke="currentColor" strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" />
      </g>
    </svg>
  )
}

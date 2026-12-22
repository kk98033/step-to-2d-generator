import type { CSSProperties } from 'react';

type BrandSize = 'sm' | 'md' | 'lg';

const DIMENSIONS: Record<BrandSize, { height: number; imgHeight: number; padX: number; radius: number }> = {
  sm: { height: 30, imgHeight: 16, padX: 8, radius: 5 },
  md: { height: 38, imgHeight: 20, padX: 11, radius: 6 },
  lg: { height: 46, imgHeight: 24, padX: 13, radius: 7 },
};

export function ForceconMark({
  size = 'sm',
  style,
}: {
  size?: BrandSize;
  style?: CSSProperties;
}) {
  const dim = DIMENSIONS[size];
  return (
    <span
      aria-label="FORCECON"
      style={{
        display: 'inline-flex',
        alignItems: 'center',
        justifyContent: 'center',
        height: dim.height,
        padding: `0 ${dim.padX}px`,
        borderRadius: dim.radius,
        background: '#2563eb',
        border: '1px solid #3b82f6',
        flexShrink: 0,
        boxSizing: 'border-box',
        ...style,
      }}
    >
      <img
        src="/forcecon-logo-white.svg"
        alt="FORCECON"
        style={{
          height: dim.imgHeight,
          width: 'auto',
          display: 'block',
          userSelect: 'none',
        }}
      />
    </span>
  );
}

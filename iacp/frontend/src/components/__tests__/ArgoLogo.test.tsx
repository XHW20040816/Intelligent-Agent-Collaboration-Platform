import { describe, expect, it } from 'vitest';
import { render } from '@testing-library/react';
import ArgoMark from '../ArgoLogo';

describe('ArgoLogo', () => {
  it('默认尺寸 32，使用最粗线宽与较大的桅顶金羊毛', () => {
    const { container } = render(<ArgoMark />);
    const svg = container.querySelector('svg');
    expect(svg).not.toBeNull();
    expect(svg).toHaveAttribute('width', '32');
    expect(svg).toHaveAttribute('height', '32');
    expect(svg).toHaveAttribute('aria-label', 'ARGO');
    expect(svg?.querySelector('path')).toHaveAttribute('stroke-width', '4.4');
    expect(svg?.querySelector('circle')).toHaveAttribute('r', '4');
  });

  it('中等尺寸（60）使用 3.2 线宽与较小圆点，并透传 className', () => {
    const { container } = render(<ArgoMark size={60} className="brand-mark" />);
    const svg = container.querySelector('svg');
    expect(svg).toHaveClass('brand-mark');
    expect(svg).toHaveAttribute('width', '60');
    expect(svg?.querySelector('path')).toHaveAttribute('stroke-width', '3.2');
    expect(svg?.querySelector('circle')).toHaveAttribute('r', '2.4');
  });

  it('大尺寸（96）使用最细线宽', () => {
    const { container } = render(<ArgoMark size={96} />);
    expect(container.querySelector('path')).toHaveAttribute('stroke-width', '2.4');
    expect(container.querySelector('circle')).toHaveAttribute('r', '2.4');
  });
});

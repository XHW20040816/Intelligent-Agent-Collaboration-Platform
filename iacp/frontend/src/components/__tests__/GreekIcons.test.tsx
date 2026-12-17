import type { ComponentType } from 'react';
import { describe, expect, it } from 'vitest';
import { render } from '@testing-library/react';
import { GreekIcons, OliveBranch, type GIconProps } from '../GreekIcons';

const entries = Object.entries(GreekIcons) as [string, ComponentType<GIconProps>][];

describe('GreekIcons', () => {
  it('导出全部图标且每个图标都可渲染为 aria-hidden 的 svg', () => {
    expect(entries).toHaveLength(29);
    const { container } = render(
      <div>
        {entries.map(([name, Icon]) => (
          <div key={name} data-testid={`icon-${name}`}>
            <Icon size={20} />
          </div>
        ))}
      </div>,
    );
    const svgs = container.querySelectorAll('svg');
    expect(svgs).toHaveLength(entries.length);
    svgs.forEach((svg) => {
      expect(svg).toHaveAttribute('aria-hidden', 'true');
      expect(svg).toHaveAttribute('width', '20');
      expect(svg).toHaveAttribute('viewBox', '0 0 24 24');
    });
  });

  it('未传尺寸时使用默认 24，并透传 style 与 className', () => {
    const { container } = render(<OliveBranch style={{ color: 'red' }} className="leaf" />);
    const svg = container.querySelector('svg');
    expect(svg).toHaveAttribute('width', '24');
    expect(svg).toHaveAttribute('height', '24');
    expect(svg).toHaveClass('leaf');
    expect(svg).toHaveStyle({ color: 'rgb(255, 0, 0)' });
  });
});

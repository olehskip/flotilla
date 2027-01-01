import { ZoomInOutlined, ZoomOutOutlined } from '@ant-design/icons';
import { Button } from 'antd';
import { type ReactNode, useState } from 'react';
import { TransformComponent, TransformWrapper } from 'react-zoom-pan-pinch';
import { ToolButton } from './HoverTooltip';

type Props = {
  children: ReactNode;
  className?: string;
  hideStage?: boolean;
  toolbar: (controls: ReactNode) => ReactNode;
  formatScale?: (scale: number) => string;
  minScale?: number;
  maxScale?: number;
  step?: number;
  centerOnInit?: boolean;
  excluded?: string[];
};

/** Let the host lay out the zoom controls alongside its own toolbar actions. */
export function ZoomPanViewport({
  children,
  className,
  hideStage = false,
  toolbar,
  formatScale = (scale) => `${Math.round(scale * 100)}%`,
  minScale = 0.25,
  maxScale = 4,
  step = 0.25,
  centerOnInit = false,
  excluded = [],
}: Props) {
  const [scale, setScale] = useState(1);
  return (
    <TransformWrapper
      minScale={minScale}
      maxScale={maxScale}
      smooth={false}
      fitOnInit={centerOnInit}
      limitToBounds={!centerOnInit && !hideStage}
      panning={{ excluded, releaseAtBounds: !centerOnInit, velocityDisabled: true }}
      wheel={{
        step,
        activationKeys: (keys) => centerOnInit || keys.includes('Control') || keys.includes('Meta'),
      }}
      doubleClick={{ excluded, mode: 'toggle' }}
      onTransform={(_, state) => setScale(state.scale)}
    >
      {({ zoomIn, zoomOut, resetTransform, centerView, fitToView }) => (
        <>
          {toolbar(
            <>
              {centerOnInit && (
                <Button type="text" size="small" onClick={() => fitToView({ animationTime: 0 })}>
                  Fit
                </Button>
              )}
              <ToolButton
                label="Zoom out"
                icon={<ZoomOutOutlined />}
                disabled={scale <= minScale}
                onClick={() => zoomOut(step, 0)}
              />
              <ToolButton
                label="Reset zoom"
                style={{ fontVariantNumeric: 'tabular-nums', minWidth: '3.4em' }}
                onClick={() => (centerOnInit ? centerView(1, 0) : resetTransform(0))}
              >
                {formatScale(scale)}
              </ToolButton>
              <ToolButton
                label="Zoom in"
                icon={<ZoomInOutlined />}
                disabled={scale >= maxScale}
                onClick={() => zoomIn(step, 0)}
              />
            </>,
          )}
          <TransformComponent
            wrapperClass={className}
            wrapperStyle={{
              display: hideStage ? 'none' : undefined,
              width: '100%',
              cursor: 'grab',
              overflowX: !centerOnInit && scale === 1 ? 'auto' : 'hidden',
            }}
            contentStyle={{ width: 'max-content' }}
          >
            {children}
          </TransformComponent>
        </>
      )}
    </TransformWrapper>
  );
}

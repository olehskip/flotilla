import { FileImageOutlined, LeftOutlined, RightOutlined } from '@ant-design/icons';
import { Button, Flex, Modal, Segmented } from 'antd';
import React, { useCallback, useMemo, useRef, useState, useEffect } from 'react';
import { MarkdownImageContext } from '../../ui/markdownImage';
import { chatImageUrl, type ChatImage, type ChatItem } from './chat';
import { toolSummary } from './ChatItems';

export type LightboxImage = { key: string; src: string; title: string };
type ChatImages = {
  url: (index: number, k: number) => string;
  open: (index: number, k: number) => void;
  openImage: (image: LightboxImage) => void;
  readPaths: ReadonlySet<string>;
};
const ChatImagesContext = React.createContext<ChatImages | null>(null);
export function useChatImages(): ChatImages {
  const value = React.useContext(ChatImagesContext);
  if (!value) throw new Error('chat images need a ChatImagesProvider above them');
  return value;
}

export const formatBytes = (bytes: number) =>
  bytes < 1_000_000
    ? `${Math.max(1, Math.round(bytes / 1000))} KB`
    : `${(bytes / 1e6).toFixed(1)} MB`;
const imageTitle = (image: ChatImage) => `${image.media_type}, ${formatBytes(image.bytes)}`;
type ProviderProps = {
  name: string;
  subagent?: string | null;
  conversation: string | null;
  items: ChatItem[];
  from: number;
  children: React.ReactNode;
};
type Selection = { image: LightboxImage; alone: boolean };
export function ChatImagesProvider(props: ProviderProps) {
  const { name, subagent = null, conversation, items, from, children } = props;
  const [shown, setShown] = useState<Selection | null>(null);
  const imageAt = useCallback(
    (index: number, k: number, title = '') => ({
      key: `${index}/${k}`,
      src: chatImageUrl(name, subagent, conversation, index, k),
      title,
    }),
    [name, subagent, conversation],
  );
  const openImage = useCallback((image: LightboxImage) => setShown({ image, alone: true }), []);
  const read = useMemo(() => {
    const readPaths: string[] = [];
    for (const item of items) {
      if (item.kind === 'tool' && item.tool === 'Read' && item.images?.length)
        readPaths.push(toolSummary(item));
    }
    return readPaths.join('\n');
  }, [items]);
  // Stable across polls, even when items are replaced.
  const value = useMemo<ChatImages>(
    () => ({
      url: (index, k) => imageAt(index, k).src,
      open: (index, k) => setShown({ image: imageAt(index, k), alone: false }),
      openImage,
      readPaths: new Set(read ? read.split('\n') : []),
    }),
    [imageAt, read, openImage],
  );
  const markdown = useMemo(() => ({ sessionName: name, openImage }), [name, openImage]);
  const gallery = () =>
    items.flatMap((item, i) =>
      (item.kind === 'user' || item.kind === 'tool') && item.images
        ? item.images.map((image) => imageAt(from + i, image.k, imageTitle(image)))
        : [],
    );
  const images = shown && !shown.alone ? gallery() : shown ? [shown.image] : [];
  return (
    <ChatImagesContext value={value}>
      <MarkdownImageContext value={markdown}>{children}</MarkdownImageContext>
      {shown && <Lightbox selection={shown} images={images} setShown={setShown} />}
    </ChatImagesContext>
  );
}

type ButtonProps = {
  src: string;
  label: string;
  placeholder: React.ReactNode;
  onOpen: () => void;
  onError?: () => void;
};
export function ImageButton({ src, label, placeholder, onOpen, onError }: ButtonProps) {
  const ref = useRef<HTMLButtonElement>(null);
  const [visible, setVisible] = useState(false);
  const [loaded, setLoaded] = useState(false);
  useEffect(() => setLoaded(false), [src]);
  useEffect(() => {
    if (visible || !ref.current) return;
    const observer = new IntersectionObserver(([e]) => e.isIntersecting && setVisible(true));
    observer.observe(ref.current);
    return () => observer.disconnect();
  }, [visible]);
  const button = { ref, className: 'flotilla-chat-image', onClick: onOpen, 'aria-label': label };
  const className = loaded ? undefined : 'flotilla-chat-image-preload';
  const onLoad = () => setLoaded(true);
  return (
    <button type="button" {...button}>
      {visible && <img alt="" decoding="async" {...{ src, className, onLoad, onError }} />}
      {(!visible || !loaded) && <span className="flotilla-chat-image-wait">{placeholder}</span>}
    </button>
  );
}
type RowProps = { index: number; images: ChatImage[]; end?: boolean };
export function ImageRow({ index, images, end = false }: RowProps) {
  const { url, open } = useChatImages();
  return (
    <Flex gap={8} wrap justify={end ? 'flex-end' : 'flex-start'}>
      {images.map((image) => {
        const { k, bytes } = image;
        const label = `Open image ${k + 1} (${imageTitle(image)})`;
        const placeholder = (
          <>
            <FileImageOutlined /> {formatBytes(bytes)}
          </>
        );
        const onOpen = () => open(index, k);
        return <ImageButton key={k} src={url(index, k)} {...{ label, placeholder, onOpen }} />;
      })}
    </Flex>
  );
}

export function HasImages({ count }: { count: number }) {
  if (!count) return null;
  const label = count === 1 ? '1 image' : `${count} images`;
  return (
    <span className="pk-text-secondary" title={label}>
      <FileImageOutlined aria-label={label} />
    </span>
  );
}

type LightboxProps = {
  images: LightboxImage[];
  selection: Selection;
  setShown: (s: Selection | null) => void;
};
const options = [
  { value: 'fit', label: 'Fit' },
  { value: 'full', label: '100%' },
];
function Lightbox({ images, selection, setShown }: LightboxProps) {
  const { image: shown, alone } = selection;
  const onShow = useCallback(
    (image: LightboxImage) => setShown({ image, alone }),
    [alone, setShown],
  );
  const [zoom, setZoom] = useState('fit');
  const position = images.findIndex((image) => image.key === shown.key);
  const current = images[position] ?? shown;
  const previous = images[position - 1];
  const next = position >= 0 ? images[position + 1] : undefined;
  useEffect(() => {
    const onKey = ({ key }: KeyboardEvent) => {
      if (key === 'ArrowLeft' && previous) onShow(previous);
      else if (key === 'ArrowRight' && next) onShow(next);
    };
    window.addEventListener('keydown', onKey);
    return () => window.removeEventListener('keydown', onKey);
  }, [previous, next, onShow]);
  const counter =
    position >= 0 && images.length > 1 ? `Image ${position + 1} of ${images.length}` : 'Image';
  const title = current.title ? `${counter} · ${current.title}` : counter;
  const step = (image: LightboxImage | undefined, icon: React.ReactNode, label: string) => (
    <Button icon={icon} disabled={!image} onClick={() => image && onShow(image)}>
      {label}
    </Button>
  );
  const className =
    zoom === 'fit' ? 'flotilla-lightbox flotilla-lightbox-fit' : 'flotilla-lightbox';
  return (
    <Modal open onCancel={() => setShown(null)} footer={null} width="95vw" centered title={title}>
      <Flex vertical gap={12}>
        <Flex gap={8} align="center" wrap>
          <Segmented aria-label="Zoom" options={options} value={zoom} onChange={setZoom} />
          {images.length > 1 && step(previous, <LeftOutlined />, 'Previous')}
          {images.length > 1 && step(next, <RightOutlined />, 'Next')}
        </Flex>
        <div className={className}>
          <img src={current.src} alt={counter} />
        </div>
      </Flex>
    </Modal>
  );
}

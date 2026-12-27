import { CloseOutlined, FileImageOutlined, PictureOutlined } from '@ant-design/icons';
import { Button, Flex, type ButtonProps } from 'antd';
import { memo, useRef, useState } from 'react';
import { ImageButton, formatBytes, useChatImages } from './ChatImages';
import { uploadImage, type Upload } from './model';

export type Attachment = { id: number; file: File; url: string };
const IMAGE_TYPES = ['image/png', 'image/jpeg', 'image/gif', 'image/webp'];
const MAX_BYTES = 20 * 1024 * 1024;
const sentCopies = new Map<string, string>();
let attachmentSeq = 0;

export function useAttachments() {
  const [items, setItems] = useState<Attachment[]>([]);
  const [refused, setRefused] = useState<string | null>(null);
  const add = (files: Iterable<File>) => {
    const added: Attachment[] = [];
    const reasons: string[] = [];
    for (const file of files) {
      if (!IMAGE_TYPES.includes(file.type)) {
        reasons.push(`${file.name || 'The file'} is not a PNG, JPEG, GIF or WebP image`);
      } else if (file.size > MAX_BYTES) {
        reasons.push(`${file.name || 'The image'} is over 20 MB`);
      } else {
        added.push({ id: ++attachmentSeq, file, url: URL.createObjectURL(file) });
      }
    }
    setRefused(reasons.join('; ') || null);
    if (added.length) setItems((current) => [...current, ...added]);
  };
  const remove = (id: number) =>
    setItems((current) => {
      const gone = current.find((item) => item.id === id);
      if (gone) URL.revokeObjectURL(gone.url);
      return current.filter((item) => item.id !== id);
    });
  const take = () => {
    setItems([]);
    setRefused(null);
    return items;
  };
  const restore = (taken: Attachment[]) => setItems((current) => [...taken, ...current]);
  return { items, refused, add, remove, take, restore };
}

function base64(file: File): Promise<string> {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result).split(',')[1]);
    reader.onerror = () => reject(reader.error);
    reader.readAsDataURL(file);
  });
}

export async function uploadAll(name: string, items: Attachment[], signal: AbortSignal) {
  const upload = async ({ file }: Attachment) => {
    const filename = file.name || `pasted.${file.type.split('/')[1]}`;
    const data = await base64(file);
    return uploadImage(name, { name: filename, media_type: file.type, data }, signal);
  };
  const uploads = await Promise.all(items.map(upload));
  uploads.forEach((upload, position) => sentCopies.set(upload.path, items[position].url));
  return uploads;
}

export const withImageLines = (text: string, uploads: Upload[]) =>
  [text.trimEnd(), ...uploads.map(({ path }) => `[image: ${path}]`)].filter(Boolean).join('\n');

export function splitImageLines(text: string): { text: string; paths: string[] } {
  const paths: string[] = [];
  const kept = text.split('\n').filter((line) => {
    const match = /^\[image: (.+)\]$/.exec(line.trim());
    if (match) paths.push(match[1]);
    return !match;
  });
  return { text: kept.join('\n').trimEnd(), paths };
}

export function imagesOnly(count: number) {
  return <span className="pk-text-secondary">{count === 1 ? '1 image' : `${count} images`}</span>;
}

type SentProps = { paths: string[]; source?: (index: number) => string };
export function SentImages({ paths, source }: SentProps) {
  const { openImage, readPaths } = useChatImages();
  const [failed, setFailed] = useState<Set<string>>(() => new Set());
  const images = paths.map((path, index) => {
    if (readPaths.has(path)) return null;
    const remote = source?.(index);
    const src = sentCopies.get(path) ?? (remote && !failed.has(remote) ? remote : null);
    const title = path.split('/').pop() ?? path;
    const icon = <FileImageOutlined />;
    if (!src)
      return (
        <span key={index} className="flotilla-chat-image flotilla-chat-image-name" title={path}>
          {icon} {title}
        </span>
      );
    const onOpen = () => openImage({ key: path, src, title });
    const fail = () => setFailed((current) => new Set(current).add(src));
    const onError = remote === src ? fail : undefined;
    const label = `Open the sent image ${title}`;
    return <ImageButton key={index} {...{ src, label, onOpen, onError }} placeholder={icon} />;
  });
  return images.some(Boolean) ? (
    <Flex gap={8} wrap justify="flex-end">
      {images}
    </Flex>
  ) : null;
}
type ChipsProps = { items: Attachment[]; onRemove: (id: number) => void };
export const AttachmentChips = memo(function AttachmentChips({ items, onRemove }: ChipsProps) {
  if (!items.length) return null;
  return (
    <Flex gap={8} wrap>
      {items.map(({ id, url, file: { name, size } }) => (
        <span key={id} className="flotilla-attachment" title={name}>
          <img src={url} alt="" />
          <span className="pk-truncate">{name || 'pasted image'}</span>
          <span className="pk-text-secondary">{formatBytes(size)}</span>
          <Button
            size="small"
            type="text"
            icon={<CloseOutlined />}
            aria-label={`Remove ${name || 'the pasted image'}`}
            onClick={() => onRemove(id)}
          />
        </span>
      ))}
    </Flex>
  );
});
type AttachProps = Pick<ButtonProps, 'size'> & {
  disabled: boolean;
  onFiles: (files: File[]) => void;
};
export function AttachButton({ disabled, onFiles, size }: AttachProps) {
  const input = useRef<HTMLInputElement>(null);
  const onClick = () => input.current?.click();
  const button = { size, disabled, onClick, title: 'Attach images (or paste, or drop them here)' };
  const accept = IMAGE_TYPES.join(',');
  const onChange = ({ target }: React.ChangeEvent<HTMLInputElement>) => {
    onFiles([...(target.files ?? [])]);
    target.value = '';
  };
  return (
    <>
      <input ref={input} type="file" accept={accept} multiple hidden onChange={onChange} />
      <Button shape="circle" icon={<PictureOutlined />} aria-label="Attach images" {...button} />
    </>
  );
}

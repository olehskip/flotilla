import { CloseOutlined, FileImageOutlined, PictureOutlined } from '@ant-design/icons';
import { Button, Flex, type ButtonProps } from 'antd';
import { memo, useEffect, useRef, useState } from 'react';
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
  const draft = useRef<Attachment[]>([]);
  const pending = useRef<{ file: File; existing?: Attachment }[]>([]);
  const mounted = useRef(true);
  const [checking, setChecking] = useState(false);
  useEffect(() => {
    const queue = pending.current;
    mounted.current = true;
    return () => {
      mounted.current = false;
      for (const { existing } of queue) {
        if (existing) URL.revokeObjectURL(existing.url);
      }
      queue.length = 0;
      for (const item of draft.current) URL.revokeObjectURL(item.url);
    };
  }, []);
  const replace = (next: Attachment[]) => {
    draft.current = next;
    setItems(next);
  };
  const add = (files: Iterable<File>) => {
    const queue = pending.current;
    const busy = queue.length > 0;
    const reasons: string[] = [];
    for (const file of files) {
      if (!IMAGE_TYPES.includes(file.type)) {
        reasons.push(`${file.name || 'The file'} is not a PNG, JPEG, GIF or WebP image`);
      } else if (file.size > MAX_BYTES) {
        reasons.push(`${file.name || 'The image'} is over 20 MB`);
      } else {
        queue.push({ file });
      }
    }
    setRefused(reasons.join('; ') || null);
    if (!busy) void drain();
  };
  const drain = async () => {
    const queue = pending.current;
    // Keep the head queued while reading so rapid pastes share one comparison loop.
    filesLoop: while (queue.length) {
      const head = queue[0];
      const { file, existing } = head;
      const candidates = draft.current.filter((item) => item.file.size === file.size);
      try {
        if (candidates.length) {
          setChecking(true);
          const data = await base64(file);
          for (const item of candidates) {
            const bytes = await base64(item.file);
            // A failed send can prepend earlier files while this read is in flight.
            if (queue[0] !== head) continue filesLoop;
            if (bytes === data && draft.current.includes(item)) {
              if (existing) URL.revokeObjectURL(existing.url);
              continue filesLoop;
            }
          }
        }
        replace([
          ...draft.current,
          existing ?? { id: ++attachmentSeq, file, url: URL.createObjectURL(file) },
        ]);
      } catch {
        if (queue[0] !== head) continue;
        if (existing) replace([...draft.current, existing]);
        setRefused(`Could not read ${file.name || 'the pasted image'}`);
      } finally {
        if (queue[0] === head) queue.shift();
      }
    }
    if (mounted.current) setChecking(false);
  };
  const remove = (id: number) => {
    const gone = draft.current.find((item) => item.id === id);
    if (gone) URL.revokeObjectURL(gone.url);
    replace(draft.current.filter((item) => item.id !== id));
  };
  const take = () => {
    replace([]);
    setRefused(null);
    return items;
  };
  const restore = (taken: Attachment[]) => {
    if (!taken.length) return;
    if (!mounted.current) {
      for (const item of taken) URL.revokeObjectURL(item.url);
      return;
    }
    const queue = pending.current;
    const busy = queue.length > 0;
    const merged = [...taken, ...draft.current];
    queue.unshift(...merged.map((existing) => ({ file: existing.file, existing })));
    replace([]);
    if (!busy) void drain();
  };
  return { items, refused, checking, add, remove, take, restore };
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

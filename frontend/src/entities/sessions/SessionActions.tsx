import { PromptInspector } from './PromptInspector';
import * as Icons from '@ant-design/icons';
import {
  Button,
  Divider,
  Drawer,
  Dropdown,
  Flex,
  Input,
  Modal,
  Space,
  Typography,
  type MenuProps,
} from 'antd';
import { useAction, useConfirmAction } from '#board-ui';
import { publishSessionMenu } from './sessionMenu';
import { useLayoutEffect, useState, type ReactNode } from 'react';
import { HoverTooltip } from '../../ui/HoverTooltip';
import { useNarrow } from '../../ui/useNarrow';
import { useVisualViewportBox } from '../../ui/useVisualViewportBox';
import { useBoard } from './board';
import { NewChildAgentDialog } from './NewChildAgentDialog';
import { SessionSettingsDialog } from './SessionSettingsDialog';
import { can, type SessionRow } from './model';
import * as ops from './operations';
import { SwitchAgentDialog, switchAgentKey } from './SwitchAgentDialog';

type Refresh = () => Promise<unknown>;

type MenuExtra = { key: string; label: ReactNode; icon?: ReactNode; onClick: () => void };

export type SessionMenuSection = {
  key: string;
  label: ReactNode;
  active?: boolean;
  onClick: () => void;
};

type SessionAction = MenuExtra & {
  ariaLabel: string;
  blocker?: Reason;
  danger?: boolean;
  loading: boolean;
};

function buttonProps({ icon, danger, blocker, loading, onClick }: SessionAction) {
  return { icon, danger, disabled: !!blocker && !loading, loading, onClick };
}

type Dialog = 'send' | 'rename' | 'switch-agent' | 'new-agent' | 'inspector';
type Panel = Dialog | 'session-settings';
type Reason = string | null;
type Confirmation = 'interrupt' | 'stop' | 'resume' | 'reload' | 'safeClear' | 'forget';
export function SessionActions(props: {
  session: SessionRow;
  refresh: Refresh;
  menu?: boolean;
  activeHeader?: boolean;
  sections?: SessionMenuSection[];
  extra?: MenuExtra[];
  size?: 'small' | 'large';
  openSettings?: boolean;
  onOpenSettingsChange?: (open: boolean) => void;
  onCreatedChild?: (childName: string) => void;
  onRenamed?: (newName: string) => void;
}) {
  const { session, refresh, menu, sections, extra, size = 'small' } = props;
  const { board, renameLocal } = useBoard();
  const confirm = useConfirmAction();
  const act = useAction();
  const [dialog, setDialog] = useState<{ key: Dialog; driver: string } | null>(null);
  const [ownSettingsOpen, setOwnSettingsOpen] = useState(false);
  const setSettingsOpen = props.onOpenSettingsChange ?? setOwnSettingsOpen;
  const close = () => setDialog(null);
  const { name, running, hibernated, driver } = session;
  const dialogProps = { session, refresh, onClose: close };
  const sdk = session.kind !== 'screen';
  const stopped = running ? null : `${name} is not running`;
  const transitioning = session.waking
    ? `${name} is waking`
    : session.reloading || confirm.pending(ops.reloadKey(name))
      ? `${name} is reloading`
      : null;
  const unavailable = transitioning ?? stopped;
  const resumeBlocker = running
    ? `${name} is running`
    : session.session_id
      ? null
      : `${name} has no conversation id yet`;

  const actions: SessionAction[] = [];
  function show(key: Panel, label: string, icon: ReactNode, aria: string, blocker?: Reason) {
    const onClick = () => {
      if (key === 'session-settings') return setSettingsOpen(true);
      setDialog({ key, driver });
    };
    const loading =
      key === 'switch-agent'
        ? act.pending(switchAgentKey(name))
        : (key === 'send' || key === 'rename') && act.pending(ops[`${key}Key`](name));
    const ariaLabel = `${aria} ${name}`;
    actions.push({ key, label, icon, ariaLabel, onClick, blocker, loading });
  }
  function command(id: Confirmation, label: string, icon: ReactNode, blocker = unavailable) {
    const key = id === 'safeClear' ? 'safe-clear' : id;
    const danger = id === 'stop' || id === 'forget' ? true : undefined;
    const loading = confirm.pending(ops[`${id}Key`](name));
    const ariaLabel = `${label.replace(/…$/, '')} ${name}`;
    const onClick = () => void ops[id](confirm, session, refresh);
    actions.push({ key, label, icon, ariaLabel, blocker, loading, danger, onClick });
  }
  const sendBlocker = transitioning || hibernated ? null : stopped;
  const stopBlocker = transitioning ?? (hibernated ? null : stopped);
  const forgetBlocker = transitioning ?? (running ? `${name} still runs` : null);
  const resumeLabel = hibernated ? 'Wake' : 'Resume';
  const switchLabel = 'Handoff / Switch agent…';
  show('inspector', 'Harness / Prompt', <Icons.FileSearchOutlined />, 'Harness / Prompt of');
  show('send', 'Send text', <Icons.SendOutlined />, 'Send text to', sendBlocker);
  if (menu && !session.parent)
    show('new-agent', 'New agent…', <Icons.CommentOutlined />, 'New agent for');
  if (can(session, 'interrupt')) command('interrupt', 'Interrupt', <Icons.PauseCircleOutlined />);
  command('stop', 'Stop', <Icons.PoweroffOutlined />, stopBlocker);
  if (sdk)
    command('resume', resumeLabel, <Icons.PlayCircleOutlined />, transitioning ?? resumeBlocker);
  command('reload', 'Reload', <Icons.SyncOutlined />);
  if (menu && sdk)
    show('switch-agent', switchLabel, <Icons.SwapOutlined />, 'Switch agent for', unavailable);
  if (can(session, 'snapshots')) command('safeClear', 'Safe compact…', <Icons.SaveOutlined />);
  show('session-settings', 'Settings…', <Icons.SettingOutlined />, 'Settings for');
  show('rename', 'Rename', <Icons.EditOutlined />, 'Rename', transitioning);
  command('forget', 'Forget', <Icons.DeleteOutlined />, forgetBlocker);
  useLayoutEffect(() => {
    if (props.activeHeader) return publishSessionMenu(name, actions);
  });
  return (
    <>
      {menu ? (
        <ActionsMenu {...{ name, actions, sections, extra, size }} />
      ) : (
        <Space size={4}>
          {actions.map((action) => (
            <HoverTooltip key={action.key} title={action.blocker ?? action.ariaLabel}>
              <Button aria-label={action.ariaLabel} {...buttonProps(action)} />
            </HoverTooltip>
          ))}
        </Space>
      )}
      {dialog?.key === 'inspector' && <PromptInspector key={name} name={name} onClose={close} />}
      {dialog?.key === 'switch-agent' && (
        <SwitchAgentDialog
          {...dialogProps}
          fromDriver={dialog.driver}
          driverModels={board.data?.driver_models}
          driverCapabilities={board.data?.driver_capabilities}
          sessions={board.data?.sessions}
        />
      )}
      {(props.openSettings ?? ownSettingsOpen) && (
        <SessionSettingsDialog
          session={{ ...session, ...board.data?.sessions[name] }}
          nativeSpawnDefault={board.data?.native_spawn}
          refresh={refresh}
          onClose={() => setSettingsOpen(false)}
        />
      )}
      {dialog?.key === 'new-agent' && (
        <NewChildAgentDialog {...dialogProps} open onCreatedChild={props.onCreatedChild} />
      )}
      <TextDialog
        open={dialog?.key === 'send'}
        onClose={close}
        title={`Send text to ${name}`}
        effect={`The text joins the queue of ${name}: flotilla sends it to the session's runner as one prompt, also while it works.`}
        label="Text"
        multiline
        okText={`Send to ${name}`}
        actionKey={ops.sendKey(name)}
        submit={(text) => ops.send(act, name, text, refresh)}
      />
      <TextDialog
        open={dialog?.key === 'rename'}
        onClose={close}
        title={`Rename ${name}`}
        effect="The board entry, its messages and cards, and the graph.json edges move to the new name."
        label="New name"
        initial={name}
        okText="Rename session"
        actionKey={ops.renameKey(name)}
        submit={(next) => {
          const trimmed = next.trim();
          return ops.rename(act, name, trimmed, refresh, () => {
            renameLocal(name, trimmed);
            props.onRenamed?.(trimmed);
          });
        }}
      />
    </>
  );
}

const scroll = { overflowY: 'auto', overscrollBehavior: 'contain' } as const;
const sheetButton = {
  block: true,
  type: 'text',
  style: {
    height: 'auto',
    minHeight: 40,
    paddingBlock: 6,
    justifyContent: 'flex-start',
    textAlign: 'left',
    whiteSpace: 'normal',
  },
} as const;

function actionLabel({ label, blocker }: SessionAction, narrow: boolean) {
  return (
    <Flex vertical align={narrow ? 'flex-start' : undefined}>
      <span>{label}</span>
      {blocker && <span className="pk-text-secondary">{blocker}</span>}
    </Flex>
  );
}

function ActionsMenu(props: {
  name: string;
  actions: SessionAction[];
  sections?: SessionMenuSection[];
  extra?: MenuExtra[];
  size: 'small' | 'large';
}) {
  const { name, actions, sections = [], extra = [], size } = props;
  const narrow = useNarrow();
  const [open, setOpen] = useState(false);
  if (!narrow && open) setOpen(false);
  const vvBox = useVisualViewportBox(narrow && open);
  const loading = actions.some((action) => action.loading && action.key !== 'reload');

  const title = `Actions of ${name}`;
  const more = { size, icon: <Icons.MoreOutlined />, 'aria-label': title, loading };
  if (narrow) {
    const run = (callback: () => void) => () => {
      setOpen(false);
      callback();
    };
    const group = (heading: string, entries: MenuExtra[], divider: boolean) => (
      <>
        {divider && <Divider style={{ margin: '4px 0' }} />}
        <Flex vertical gap={4}>
          <span className="pk-text-secondary">{heading}</span>
          <div className="flotilla-menu">
            {entries.map(({ key, label, onClick, ...button }) => (
              <Button key={key} {...sheetButton} {...button} onClick={run(onClick)}>
                {label}
              </Button>
            ))}
          </div>
        </Flex>
      </>
    );
    const controls = actions.map((action) => ({
      key: action.key,
      label: actionLabel(action, true),
      ...buttonProps(action),
    }));
    return (
      <>
        <Button
          {...more}
          type="text"
          aria-haspopup="dialog"
          aria-expanded={open}
          onClick={() => {
            if (document.activeElement instanceof HTMLElement) document.activeElement.blur();
            setOpen(true);
          }}
        />
        <Drawer
          title={title}
          placement="bottom"
          size={vvBox ? Math.floor(vvBox.height * 0.75) : '75%'}
          open={open}
          onClose={() => setOpen(false)}
          styles={{
            root: vvBox ? { top: vvBox.top, bottom: 'auto', height: vvBox.height } : undefined,
            body: { ...scroll, padding: '12px 16px calc(12px + env(safe-area-inset-bottom, 0px))' },
          }}
          destroyOnHidden
        >
          <Flex vertical gap={8}>
            {sections.length > 0 && (
              <Flex vertical gap={6}>
                <span className="pk-text-secondary">Sections</span>
                <nav aria-label={`Sections of ${name}`}>
                  <Flex gap={8} wrap>
                    {sections.map((section) => (
                      <Button
                        key={section.key}
                        type={section.active ? 'primary' : 'default'}
                        aria-current={section.active ? 'page' : undefined}
                        style={{ minHeight: 40 }}
                        onClick={run(section.onClick)}
                      >
                        {section.label}
                      </Button>
                    ))}
                  </Flex>
                </nav>
              </Flex>
            )}
            {extra.length > 0 && group('View', extra, sections.length > 0)}
            {group('Actions', controls, sections.length + extra.length > 0)}
          </Flex>
        </Drawer>
      </>
    );
  }

  const items: MenuProps['items'] = actions.map((action) => ({
    key: action.key,
    icon: action.icon,
    danger: action.danger,
    disabled: !!action.blocker,
    label: actionLabel(action, false),
  }));
  if (extra.length) {
    items.push({ type: 'divider' }, ...extra.map(({ key, icon, label }) => ({ key, icon, label })));
  }
  const onClick: MenuProps['onClick'] = ({ key }) =>
    [...extra, ...actions].find((entry) => entry.key === key)?.onClick();
  return (
    <Dropdown
      menu={{ items, onClick }}
      trigger={['click']}
      styles={{ menu: { ...scroll, maxHeight: 'min(75dvh, 560px)' } }}
    >
      <Button {...more} type="text" />
    </Dropdown>
  );
}

export function TextDialog(props: {
  open: boolean;
  onClose: () => void;
  title: string;
  effect: string;
  label: string;
  initial?: string;
  multiline?: boolean;
  okText: string;
  actionKey: string;
  submit: (text: string) => Promise<{ status: string }>;
}) {
  const act = useAction();
  const { initial = '', actionKey, onClose, title, open, okText } = props;
  const [text, setText] = useState(initial);
  const pending = act.pending(actionKey);
  const error = act.error(actionKey);
  const ok = async () => {
    if ((await props.submit(text)).status === 'ok') onClose();
  };
  const input = {
    'aria-label': props.label,
    value: text,
    onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => {
      setText(event.target.value);
      act.clearError(actionKey);
    },
  };
  return (
    <Modal
      {...{ title, open, okText }}
      onCancel={onClose}
      onOk={() => void ok()}
      okButtonProps={{ disabled: !text.trim() }}
      confirmLoading={pending}
      {...ops.modalLock(pending)}
      afterOpenChange={(visible) => {
        // Reset once closed: a reset after the opening animation would drop text typed meanwhile.
        if (visible) return;
        setText(initial);
        act.clearError(actionKey);
      }}
      destroyOnHidden
    >
      <Flex vertical gap={8}>
        <p>{props.effect}</p>
        {props.multiline ? (
          <Input.TextArea {...input} autoSize={{ minRows: 3, maxRows: 12 }} />
        ) : (
          <Input {...input} onPressEnter={() => text.trim() && void ok()} />
        )}
        {error && <Typography.Text type="danger">{error}</Typography.Text>}
      </Flex>
    </Modal>
  );
}

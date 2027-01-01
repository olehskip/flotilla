import { CloseOutlined, ExclamationCircleOutlined, WarningOutlined } from '@ant-design/icons';
import { Button } from 'antd';
import { useState, type ReactNode } from 'react';
import { Link } from '../../app/router';
import {
  dismissWarnings,
  doctorBannerSummary,
  isWarningsDismissed,
  warningsFingerprint,
} from './doctorWarnings';
import type { StartupWarning } from './model';
import { refreshDoctorTools, useDoctorTools } from './toolsStore';

/** Compact dismissible board banner surfacing active startup doctor warnings. */
export function DoctorWarningBanner(props?: {
  warnings?: StartupWarning[];
  loading?: boolean;
  onRecheck?: () => void;
  narrow?: boolean;
}): ReactNode {
  const store = useDoctorTools();
  const [dismissedFp, setDismissedFp] = useState<string>('');
  const warnings = props?.warnings ?? store.data?.startup_warnings ?? [];
  const loading = props?.loading ?? store.loading;
  const fingerprint = warningsFingerprint(warnings);
  if (fingerprint === '' || dismissedFp === fingerprint || isWarningsDismissed(warnings)) {
    return null;
  }
  const summary = doctorBannerSummary(warnings);
  if (!summary) return null;

  const isError = summary.severity === 'error';
  const handleRecheck = () => {
    if (props?.onRecheck) {
      props.onRecheck();
    } else {
      void refreshDoctorTools(true);
    }
  };
  const handleDismiss = () => {
    setDismissedFp(dismissWarnings(warnings));
  };

  return (
    <div
      role={isError ? 'alert' : 'status'}
      className={`flotilla-doctor-banner${isError ? ' flotilla-doctor-banner--error' : ''}${props?.narrow ? ' flotilla-doctor-banner--narrow' : ''}`}
    >
      <div className="flotilla-doctor-banner-main">
        <span className="flotilla-doctor-banner-icon" aria-hidden="true">
          {isError ? <ExclamationCircleOutlined /> : <WarningOutlined />}
        </span>
        <span className="flotilla-doctor-banner-headline">{summary.headline}</span>
      </div>
      <div className="flotilla-doctor-banner-actions">
        <Link to="/settings#tools">Inspect in Tools &amp; Doctor</Link>
        <Button size="small" loading={loading} onClick={handleRecheck}>
          Re-check
        </Button>
        <Button
          type="text"
          size="small"
          icon={<CloseOutlined />}
          aria-label="Dismiss doctor warnings"
          onClick={handleDismiss}
        />
      </div>
    </div>
  );
}

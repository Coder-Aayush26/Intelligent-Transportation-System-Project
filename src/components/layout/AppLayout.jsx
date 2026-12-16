import { useState, useEffect, useCallback } from 'react';
import { Outlet, useLocation } from 'react-router-dom';
import Sidebar from './Sidebar';
import Topbar from './Topbar';
import RealtimeToast from './RealtimeToast';
import LocationPromptModal from '../common/LocationPromptModal';
import EmergencyVerificationCard from '../incident/EmergencyVerificationCard';
import { useAppLocation } from '../../context/LocationContext';
import {
  OFFLINE_QUEUE_EVENT,
  flushOfflineReports,
  getPendingOfflineReports,
} from '../../services/offlineQueue';
import './AppLayout.css';

const TITLES = {
  '/app/dashboard': 'Search location…',
  '/app/report': 'New incident report',
  '/app/profile': 'My profile',
  '/app/analytics': 'GIS Hotspots & Historical Safety Analytics',
  '/app/authority': 'City Authority & Emergency Operations Center',
};

export default function AppLayout() {
  const { pathname } = useLocation();
  const title = TITLES[pathname] || 'Search location…';
  const { 
    deviceLocation, 
    permissionState, 
    requestDeviceLocation, 
    isLocating,
    isLocationPromptOpen,
    closeLocationPrompt,
  } = useAppLocation();

  const [isOffline, setIsOffline] = useState(
    () => typeof navigator !== 'undefined' && navigator.onLine === false
  );
  const [pendingOfflineCount, setPendingOfflineCount] = useState(0);
  const [syncingOffline, setSyncingOffline] = useState(false);
  const [syncFeedback, setSyncFeedback] = useState('');

  const runOfflineSync = useCallback(async () => {
    setSyncingOffline(true);
    try {
      const res = await flushOfflineReports();
      setPendingOfflineCount(res.remaining);
      if (res.synced > 0) {
        setSyncFeedback(
          `Synced ${res.synced} queued offline report${res.synced > 1 ? 's' : ''}.`
        );
        setTimeout(() => setSyncFeedback(''), 5000);
      }
    } finally {
      setSyncingOffline(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    getPendingOfflineReports()
      .then((items) => {
        if (!active) return;
        setPendingOfflineCount(items.length);
        if (items.length > 0 && (typeof navigator === 'undefined' || navigator.onLine !== false)) {
          runOfflineSync();
        }
      })
      .catch(() => {});

    const handleOnline = () => {
      setIsOffline(false);
      runOfflineSync();
    };
    const handleOffline = () => {
      setIsOffline(true);
    };
    const handleQueueUpdated = (e) => {
      const nextCount = e?.detail?.count;
      if (typeof nextCount === 'number') {
        setPendingOfflineCount(nextCount);
      } else {
        getPendingOfflineReports()
          .then((items) => {
            if (active) setPendingOfflineCount(items.length);
          })
          .catch(() => {});
      }
    };
    const handleSwMessage = (event) => {
      if (event?.data?.type === 'ITS_FLUSH_OFFLINE_QUEUE') {
        runOfflineSync();
      }
    };

    window.addEventListener('online', handleOnline);
    window.addEventListener('offline', handleOffline);
    window.addEventListener(OFFLINE_QUEUE_EVENT, handleQueueUpdated);
    if (typeof navigator !== 'undefined' && 'serviceWorker' in navigator) {
      navigator.serviceWorker.addEventListener('message', handleSwMessage);
    }

    return () => {
      active = false;
      window.removeEventListener('online', handleOnline);
      window.removeEventListener('offline', handleOffline);
      window.removeEventListener(OFFLINE_QUEUE_EVENT, handleQueueUpdated);
      if (typeof navigator !== 'undefined' && 'serviceWorker' in navigator) {
        navigator.serviceWorker.removeEventListener('message', handleSwMessage);
      }
    };
  }, [runOfflineSync]);

  return (
    <div className="app-shell">
      <Sidebar />
      <RealtimeToast />
      <EmergencyVerificationCard />
      <LocationPromptModal 
        isOpen={isLocationPromptOpen} 
        onClose={closeLocationPrompt} 
      />
      <main>
        <Topbar title={title} />
        {(isOffline || pendingOfflineCount > 0 || syncFeedback) && (
          <div className={`offline-sync-banner ${isOffline ? 'is-offline' : 'is-syncing'}`} role="status">
            <div className="offline-sync-text">
              <span>{isOffline ? '📡' : syncingOffline ? '🔄' : '✅'}</span>
              <span>
                {isOffline
                  ? `Offline Mode — App shell & cached map tiles active.${pendingOfflineCount > 0 ? ` ${pendingOfflineCount} report(s) queued in IndexedDB.` : ''}`
                  : pendingOfflineCount > 0
                    ? `${pendingOfflineCount} offline report(s) waiting in sync queue.`
                    : syncFeedback}
              </span>
            </div>
            {!isOffline && pendingOfflineCount > 0 && (
              <button
                type="button"
                className="offline-sync-btn"
                onClick={runOfflineSync}
                disabled={syncingOffline}
              >
                {syncingOffline ? 'Syncing…' : 'Sync Now'}
              </button>
            )}
          </div>
        )}
        {!deviceLocation && permissionState !== 'denied' && (
          <div className="location-prompt-banner">
            <div className="loc-prompt-content">
              <span className="loc-prompt-icon">📍</span>
              <div className="loc-prompt-text">
                <strong>Enable GPS Location</strong>
                <span>Allow GPS access so ITS can continuously show and calculate nearby traffic incidents around you.</span>
              </div>
            </div>
            <button
              type="button"
              className="loc-prompt-btn"
              onClick={() => requestDeviceLocation(true)}
              disabled={isLocating}
            >
              {isLocating ? 'Acquiring GPS…' : 'Allow GPS Access'}
            </button>
          </div>
        )}
        <div className="content">
          <Outlet />
        </div>
      </main>
    </div>
  );
}

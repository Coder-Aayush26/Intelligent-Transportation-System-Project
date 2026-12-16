import { useEffect, useState, useCallback, useMemo } from 'react';
import { useNavigate } from 'react-router-dom';
import { fetchIncidents, fetchStats } from '../api/incidents';
import { evaluateMonitoredRoutes, subscribeFavorites } from '../services/favoritesStorage';
import { useAppLocation } from '../context/useAppLocation';
import { useRealtime } from '../context/useRealtime';
import { mapLegend, incidents as mockIncidents } from '../data/mockData';
import LiveMap from '../components/dashboard/LiveMap';
import StatsRow from '../components/dashboard/StatsRow';
import ActiveIncidentsPanel from '../components/dashboard/ActiveIncidentsPanel';
import './DashboardPage.css';

const EMPTY_STATS = [
  { value: 0, label: 'Total Active Incidents', sub: 'Live updates' },
  { value: 0, label: 'High Confidence', sub: '> 80% confidence' },
  { value: 0, label: 'Reports Today', sub: 'Submitted today' },
  { value: 0, label: 'Verified Today', sub: '≥ 1 confirmation' },
];

export default function DashboardPage() {
  const navigate = useNavigate();
  const { 
    permissionState, 
    locationError, 
    clearLocationError 
  } = useAppLocation();
  const { subscribe } = useRealtime();

  const [incidents, setIncidents] = useState([]);
  const [stats, setStats] = useState(EMPTY_STATS);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState(null);
  const [routeAlerts, setRouteAlerts] = useState([]);
  const [dismissedRouteAlertKey, setDismissedRouteAlertKey] = useState('');

  // Category filter state (all enabled by default)
  const [activeCategories, setActiveCategories] = useState(() => {
    const initial = {};
    mapLegend.forEach((item) => { initial[item.label] = true; });
    return initial;
  });

  const [activeSeverity, setActiveSeverity] = useState('All');
  const [incidentsVisible, setIncidentsVisible] = useState(true);

  const loadData = useCallback(async () => {
    setLoading(true);
    setError(null);
    try {
      const [incResult, statsResult] = await Promise.allSettled([
        fetchIncidents(),
        fetchStats(),
      ]);

      if (incResult.status === 'rejected') {
        throw incResult.reason || new Error('Failed to load incident records from server.');
      }

      const incList = Array.isArray(incResult.value) ? incResult.value : [];
      setIncidents(incList);

      const statsData = statsResult.status === 'fulfilled' ? statsResult.value : null;

      // Derive metrics accurately from real incident data + stats endpoint
      const highConfCount = incList.filter((i) => (i.confidence || 0) >= 80).length;
      const verifiedCount = incList.filter((i) => (i.verifications || 0) >= 1 || (i.nearbyVerifications || 0) >= 1).length;

      setStats([
        {
          value: statsData?.totalActive ?? incList.length,
          label: 'Total Active Incidents',
          sub: 'Live updates',
        },
        {
          value: statsData?.highConfidence ?? highConfCount,
          label: 'High Confidence',
          sub: '> 80% confidence',
        },
        {
          value: statsData?.reportsToday ?? 0,
          label: 'Reports Today',
          sub: 'Submitted today',
        },
        {
          value: statsData?.verifiedToday ?? verifiedCount,
          label: 'Verified Today',
          sub: '≥ 1 confirmation',
        },
      ]);
    } catch (err) {
      console.error('Failed to load dashboard data:', err);
      // Fallback to mock incidents so live map is never empty or stuck
      const fallbackList = mockIncidents || [];
      setIncidents(fallbackList);
      const highConfCount = fallbackList.filter((i) => (i.confidence || 0) >= 80).length;
      setStats([
        { value: fallbackList.length, label: 'Total Active Incidents', sub: 'Offline preview' },
        { value: highConfCount, label: 'High Confidence', sub: '> 80% confidence' },
        { value: 0, label: 'Reports Today', sub: 'Offline preview' },
        { value: 2, label: 'Verified Today', sub: '≥ 1 confirmation' },
      ]);
      const isDev = Boolean(import.meta.env.DEV);
      setError(
        isDev
          ? 'Backend service is offline or starting up on http://127.0.0.1:8000. Displaying local preview incidents.'
          : 'Unable to retrieve live incidents from the server. Displaying cached preview.'
      );
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    let active = true;
    Promise.resolve().then(() => {
      if (active) loadData();
    });
    return () => {
      active = false;
    };
  }, [loadData]);

  // Live streaming subscription: stream incidents into the dashboard in real-time
  useEffect(() => {
    const unsubCreated = subscribe('incident_created', (newInc) => {
      setIncidents((prev) => {
        if (prev.some((i) => i.id === newInc.id)) return prev;
        return [newInc, ...prev];
      });
      setStats((prevStats) =>
        prevStats.map((st) => {
          if (st.label === 'Total Active Incidents') return { ...st, value: Number(st.value) + 1 };
          if (st.label === 'Reports Today') return { ...st, value: Number(st.value) + 1 };
          if (st.label === 'High Confidence' && (newInc.confidence || 50) >= 80) return { ...st, value: Number(st.value) + 1 };
          return st;
        })
      );
    });

    const unsubVerified = subscribe('incident_verified', (verifData) => {
      setIncidents((prev) =>
        prev.map((i) => {
          if (i.id === verifData.incident_id) {
            return {
              ...i,
              confidence: verifData.confidence,
              verifications: verifData.verifications,
              nearbyVerifications: verifData.nearbyVerifications,
              contradictions: verifData.contradictions,
            };
          }
          return i;
        })
      );
    });

    const unsubResolved = subscribe('incident_resolved', (resolvedInc) => {
      setIncidents((prev) => prev.filter((i) => i.id !== resolvedInc.id));
      setStats((prevStats) =>
        prevStats.map((st) => {
          if (st.label === 'Total Active Incidents') return { ...st, value: Math.max(0, Number(st.value) - 1) };
          if (st.label === 'Verified Today') return { ...st, value: Number(st.value) + 1 };
          return st;
        })
      );
    });

    return () => {
      unsubCreated();
      unsubVerified();
      unsubResolved();
    };
  }, [subscribe]);

  const handleToggleCategory = (cat) => {
    setActiveCategories((prev) => ({
      ...prev,
      [cat]: !prev[cat],
    }));
  };

  const handleResetCategories = () => {
    const allActive = {};
    mapLegend.forEach((item) => { allActive[item.label] = true; });
    setActiveCategories(allActive);
    setActiveSeverity('All');
  };

  // Filter incidents for display in both LiveMap and ActiveIncidentsPanel
  const filteredIncidents = useMemo(() => {
    return incidents.filter((inc) => {
      const cat = inc.category || 'Other';
      if (activeCategories[cat] === false) return false;
      if (activeSeverity !== 'All') {
        const incSev = (inc.severity || 'Medium').toLowerCase();
        if (incSev !== activeSeverity.toLowerCase()) return false;
      }
      return true;
    });
  }, [incidents, activeCategories, activeSeverity]);

  useEffect(() => {
    let active = true;
    const runEvaluation = async () => {
      try {
        const matches = await evaluateMonitoredRoutes(incidents, 450);
        if (active) setRouteAlerts(matches);
      } catch {
        if (active) setRouteAlerts([]);
      }
    };
    runEvaluation();
    const unsubFavs = subscribeFavorites(runEvaluation);
    return () => {
      active = false;
      unsubFavs();
    };
  }, [incidents]);

  const routeAlertSummaryKey = useMemo(
    () => routeAlerts.map((a) => `${a.route.id}:${a.count}`).join('|'),
    [routeAlerts]
  );

  const primaryRouteAlert = routeAlerts.length > 0 ? routeAlerts[0] : null;

  return (
    <div className="dashboard-container">
      {/* ── Error Banner with Retry ── */}
      {error && (
        <div className="dash-error-banner" role="alert">
          <span>⚠️ {error}</span>
          <button type="button" className="dash-retry-btn" onClick={loadData}>
            ↻ Retry
          </button>
        </div>
      )}

      {/* ── Permission Notice Banner ── */}
      {(permissionState === 'denied' || locationError) && (
        <div className="dash-info-banner" role="status">
          <span>
            📍 <b>Location notice:</b> Device location access is unavailable. You can search any city or area in the top search bar.
          </span>
          <button
            type="button"
            className="dash-dismiss-btn"
            onClick={clearLocationError}
            aria-label="Dismiss location notice"
          >
            ✕
          </button>
        </div>
      )}

      {/* ── Route-Aware Polyline Hazard Alert Banner ── */}
      {primaryRouteAlert && dismissedRouteAlertKey !== routeAlertSummaryKey && (
        <div className="dash-route-banner" role="alert">
          <div className="dash-route-banner-text">
            <span>⚠️</span>
            <span>
              <b>
                {primaryRouteAlert.count} active hazard{primaryRouteAlert.count > 1 ? 's' : ''}
              </b>{' '}
              along your <b>{primaryRouteAlert.route.name}</b> route ({primaryRouteAlert.route.from.split(',')[0]} → {primaryRouteAlert.route.to.split(',')[0]})
              {routeAlerts.length > 1
                ? ` • +${routeAlerts.length - 1} other monitored route${routeAlerts.length > 2 ? 's' : ''}`
                : ''}
            </span>
          </div>
          <div className="dash-route-banner-actions">
            <button
              type="button"
              className="dash-route-inspect-btn"
              onClick={() => navigate(`/app/dashboard?route=${encodeURIComponent(primaryRouteAlert.route.id)}`)}
            >
              Inspect Route
            </button>
            <button
              type="button"
              className="dash-dismiss-btn"
              onClick={() => setDismissedRouteAlertKey(routeAlertSummaryKey)}
              aria-label="Dismiss route hazard alert"
            >
              ✕
            </button>
          </div>
        </div>
      )}

      <div className="dash-grid">
        <div>
          <LiveMap
            incidents={incidents}
            loading={loading}
            activeCategories={activeCategories}
            onToggleCategory={handleToggleCategory}
            onResetCategories={handleResetCategories}
            activeSeverity={activeSeverity}
            onSelectSeverity={setActiveSeverity}
            incidentsVisible={incidentsVisible}
            onToggleIncidentsVisible={setIncidentsVisible}
          />
          <StatsRow stats={stats} />
        </div>
        <ActiveIncidentsPanel
          incidents={filteredIncidents}
          loading={loading}
          onRetry={loadData}
          hasError={!!error}
        />
      </div>
    </div>
  );
}

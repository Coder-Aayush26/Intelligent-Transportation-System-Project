import { createContext, useContext, useState, useEffect, useCallback, useRef } from 'react';
import { reverseGeocode } from '../api/location';
import { updateUserLocation } from '../api/users';
import { useAuth } from './AuthContext';

const LocationContext = createContext(null);

const DEFAULT_CENTER = {
  lat: 22.7196,
  lng: 75.8577,
  label: 'Indore, Madhya Pradesh',
  isCustom: false,
};

function haversineMeters(lat1, lon1, lat2, lon2) {
  const R = 6371000;
  const dLat = ((lat2 - lat1) * Math.PI) / 180;
  const dLon = ((lon2 - lon1) * Math.PI) / 180;
  const a =
    Math.sin(dLat / 2) * Math.sin(dLat / 2) +
    Math.cos((lat1 * Math.PI) / 180) *
      Math.cos((lat2 * Math.PI) / 180) *
      Math.sin(dLon / 2) *
      Math.sin(dLon / 2);
  const c = 2 * Math.atan2(Math.sqrt(a), Math.sqrt(1 - a));
  return R * c;
}

export function LocationProvider({ children }) {
  const { user, isLoggedIn } = useAuth();
  const watchIdRef = useRef(null);
  const lastSavedCoordsRef = useRef({ lat: null, lng: null, time: 0 });
  const lastGeocodedRef = useRef({ lat: null, lng: null, label: '' });
  const hasInitializedRef = useRef(false);
  const wasLoggedInRef = useRef(false);
  const [recenterNonce, setRecenterNonce] = useState(0);

  const [deviceLocation, setDeviceLocation] = useState(() => {
    try {
      const lat = parseFloat(sessionStorage.getItem('its_device_lat') || sessionStorage.getItem('its_lat') || '');
      const lng = parseFloat(sessionStorage.getItem('its_device_lng') || sessionStorage.getItem('its_lng') || '');
      const locality = sessionStorage.getItem('its_device_locality') || '';
      if (!isNaN(lat) && !isNaN(lng)) {
        return { lat, lng, locality, permissionState: 'granted' };
      }
    } catch {
      // ignore
    }
    return null;
  });

  const [selectedLocation, setSelectedLocation] = useState(() => {
    try {
      const saved = sessionStorage.getItem('its_selected_loc');
      if (saved) {
        const parsed = JSON.parse(saved);
        if (parsed?.lat != null && parsed?.lng != null) {
          return parsed;
        }
      }
      const lat = parseFloat(sessionStorage.getItem('its_lat') || '');
      const lng = parseFloat(sessionStorage.getItem('its_lng') || '');
      const locality = sessionStorage.getItem('its_device_locality') || '';
      if (!isNaN(lat) && !isNaN(lng)) {
        return { lat, lng, label: locality || `${lat.toFixed(4)}, ${lng.toFixed(4)}`, isCustom: false };
      }
    } catch {
      // fallback
    }
    return DEFAULT_CENTER;
  });

  const [isLocating, setIsLocating] = useState(false);
  const [locationError, setLocationError] = useState(null);
  const [permissionState, setPermissionState] = useState(() => {
    if (sessionStorage.getItem('its_device_lat')) return 'granted';
    return 'prompt';
  });

  const locatingRef = useRef(false);
  const deviceLocationRef = useRef(deviceLocation);
  useEffect(() => {
    deviceLocationRef.current = deviceLocation;
  }, [deviceLocation]);

  // Big post-auth dialog state
  const [isLocationPromptOpen, setIsLocationPromptOpen] = useState(false);

  const openLocationPrompt = useCallback(() => {
    try {
      sessionStorage.removeItem('its_loc_prompt_dismissed');
    } catch {
      // ignore
    }
    setIsLocationPromptOpen(true);
  }, []);

  const closeLocationPrompt = useCallback((dontShowAgainThisSession = true) => {
    if (dontShowAgainThisSession) {
      try {
        sessionStorage.setItem('its_loc_prompt_dismissed', '1');
      } catch {
        // ignore
      }
    }
    setIsLocationPromptOpen(false);
  }, []);

  // Sync user location update with backend whenever authenticated
  const syncLocationWithBackend = useCallback(async (lat, lng) => {
    const token = localStorage.getItem('its_token');
    if (!token) return;
    try {
      await updateUserLocation(lat, lng);
    } catch (err) {
      console.warn('Failed to save location to backend:', err);
    }
  }, []);

  const requestDeviceLocation = useCallback((force = false) => {
    return new Promise((resolve, reject) => {
      if (!force && locatingRef.current) {
        if (deviceLocationRef.current) return resolve(deviceLocationRef.current);
        return reject(new Error('Location request already in progress'));
      }
      locatingRef.current = true;
      setIsLocating(true);
      setLocationError(null);

      if (typeof window === 'undefined' || !navigator.geolocation) {
        locatingRef.current = false;
        setIsLocating(false);
        setPermissionState('unavailable');
        const errDesc = 'Geolocation is not supported by your browser. Please search for your location manually.';
        setLocationError(errDesc);
        return reject(new Error(errDesc));
      }

      const onPosSuccess = async (pos) => {
        locatingRef.current = false;
        setIsLocating(false);
        const { latitude, longitude, accuracy } = pos.coords;

        setPermissionState('granted');
        setLocationError(null);

        // Reuse cached locality name if we already reverse-geocoded within 100m
        let localityName = lastGeocodedRef.current.label || `${latitude.toFixed(4)}, ${longitude.toFixed(4)}`;
        const geoDist =
          lastGeocodedRef.current.lat != null && lastGeocodedRef.current.lng != null
            ? haversineMeters(lastGeocodedRef.current.lat, lastGeocodedRef.current.lng, latitude, longitude)
            : Infinity;

        if (force || !lastGeocodedRef.current.label || geoDist >= 100) {
          try {
            const rev = await reverseGeocode(latitude, longitude);
            if (rev?.displayName) {
              localityName = rev.locality || rev.city || rev.displayName.split(',')[0];
              lastGeocodedRef.current = { lat: latitude, lng: longitude, label: localityName };
            }
          } catch {
            // fallback
          }
        }

        const devLoc = {
          lat: latitude,
          lng: longitude,
          accuracy: accuracy || 0,
          locality: localityName,
          permissionState: 'granted',
        };

        // Ignore sub-25m stationary GPS drift unless forced or initial acquisition
        const prevDev = deviceLocationRef.current;
        const devMovedMeters =
          prevDev?.lat != null && prevDev?.lng != null
            ? haversineMeters(prevDev.lat, prevDev.lng, latitude, longitude)
            : Infinity;

        if (force || !prevDev || devMovedMeters >= 25) {
          deviceLocationRef.current = devLoc;
          setDeviceLocation(devLoc);
        }

        try {
          sessionStorage.setItem('its_device_lat', String(latitude));
          sessionStorage.setItem('its_device_lng', String(longitude));
          sessionStorage.setItem('its_lat', String(latitude));
          sessionStorage.setItem('its_lng', String(longitude));
          sessionStorage.setItem('its_device_locality', localityName);
        } catch {
          // ignore
        }

        // Only update selectedLocation when explicitly forced or not yet locked onto a custom search
        setSelectedLocation((prev) => {
          if (force || !prev.isCustom) {
            const prevDist =
              prev?.lat != null && prev?.lng != null
                ? haversineMeters(prev.lat, prev.lng, latitude, longitude)
                : Infinity;
            if (!force && prevDist < 25 && prev?.label === localityName) {
              return prev;
            }
            sessionStorage.removeItem('its_selected_loc');
            return {
              lat: latitude,
              lng: longitude,
              label: localityName,
              isCustom: false,
            };
          }
          return prev;
        });

        if (force) {
          setRecenterNonce((n) => n + 1);
        }

        const now = Date.now();
        const lastSaved = lastSavedCoordsRef.current;
        const savedDist =
          lastSaved.lat != null && lastSaved.lng != null
            ? haversineMeters(lastSaved.lat, lastSaved.lng, latitude, longitude)
            : Infinity;
        if (force || lastSaved.lat == null || savedDist >= 50 || now - lastSaved.time >= 60000) {
          lastSavedCoordsRef.current = { lat: latitude, lng: longitude, time: now };
          syncLocationWithBackend(latitude, longitude);
        }
        resolve(devLoc);
      };

      const onPosError = (err) => {
        locatingRef.current = false;
        setIsLocating(false);
        if (err.code === 1) {
          // PERMISSION_DENIED
          setPermissionState('denied');
          setLocationError('Location permission denied. You can search for cities and localities manually in the search bar above.');
        } else if (err.code === 2) {
          // POSITION_UNAVAILABLE
          setPermissionState('unavailable');
          setLocationError('Device location is temporarily unavailable. Manual search remains fully functional.');
        } else {
          // TIMEOUT or unknown
          setPermissionState('unavailable');
          setLocationError('Location request timed out. Please try refreshing or search manually.');
        }
        reject(err);
      };

      // Attempt 1: High accuracy GNSS/hardware (timeout 5s)
      navigator.geolocation.getCurrentPosition(
        onPosSuccess,
        (err) => {
          if (err.code === 1) {
            // Permission denied - do not retry
            onPosError(err);
          } else {
            // Timeout or position unavailable - retry immediately with standard accuracy (Wi-Fi/cellular)
            navigator.geolocation.getCurrentPosition(
              onPosSuccess,
              onPosError,
              { timeout: 6000, maximumAge: 60000, enableHighAccuracy: false }
            );
          }
        },
        { timeout: 5000, maximumAge: 30000, enableHighAccuracy: true }
      );
    });
  }, [syncLocationWithBackend]);

  // Eagerly query and fetch real GPS location ONCE on mount
  useEffect(() => {
    if (hasInitializedRef.current) return;
    hasInitializedRef.current = true;

    let permStatus = null;
    if (typeof navigator !== 'undefined' && navigator.permissions?.query) {
      navigator.permissions.query({ name: 'geolocation' }).then((status) => {
        permStatus = status;
        setPermissionState(status.state);
        if (status.state !== 'denied') {
          requestDeviceLocation(false).catch(() => {});
        }
        status.onchange = () => {
          setPermissionState(status.state);
          if (status.state === 'granted') {
            requestDeviceLocation(true).catch(() => {});
          }
        };
      }).catch(() => {
        requestDeviceLocation(false).catch(() => {});
      });
    } else {
      requestDeviceLocation(false).catch(() => {});
    }

    return () => {
      if (permStatus) permStatus.onchange = null;
    };
  }, [requestDeviceLocation]);

  // On login transition: sync cached coords or trigger prompt / one-time silent refresh
  useEffect(() => {
    if (!isLoggedIn) {
      wasLoggedInRef.current = false;
      return;
    }
    if (wasLoggedInRef.current) return;
    wasLoggedInRef.current = true;

    const savedLat = parseFloat(sessionStorage.getItem('its_device_lat') || '');
    const savedLng = parseFloat(sessionStorage.getItem('its_device_lng') || '');
    if (!isNaN(savedLat) && !isNaN(savedLng)) {
      syncLocationWithBackend(savedLat, savedLng);
    }

    const isDismissed = sessionStorage.getItem('its_loc_prompt_dismissed') === '1';
    if (permissionState === 'granted' || sessionStorage.getItem('its_device_lat')) {
      if (!deviceLocationRef.current) {
        requestDeviceLocation(false).catch(() => {});
      }
      return;
    }

    if (!isDismissed) {
      setIsLocationPromptOpen(true);
    }
  }, [isLoggedIn, permissionState, requestDeviceLocation, syncLocationWithBackend]);

  // Continuously watch position so the blue dot tracks real movement (filtering stationary GPS drift)
  useEffect(() => {
    if (typeof window === 'undefined' || !navigator.geolocation) return;

    const watchId = navigator.geolocation.watchPosition(
      (pos) => {
        const { latitude, longitude, accuracy } = pos.coords;
        setPermissionState('granted');
        setLocationError(null);

        const prevDev = deviceLocationRef.current;
        const moveMeters =
          prevDev?.lat != null && prevDev?.lng != null
            ? haversineMeters(prevDev.lat, prevDev.lng, latitude, longitude)
            : Infinity;

        // Filter out < 25m stationary GPS/Wi-Fi jitter so downstream queries and blue dot stay steady
        if (prevDev && moveMeters < 25) {
          return;
        }

        const updatedDev = {
          ...(prevDev || {}),
          lat: latitude,
          lng: longitude,
          accuracy: accuracy || 0,
          permissionState: 'granted',
        };
        deviceLocationRef.current = updatedDev;
        setDeviceLocation(updatedDev);

        try {
          sessionStorage.setItem('its_device_lat', String(latitude));
          sessionStorage.setItem('its_device_lng', String(longitude));
          sessionStorage.setItem('its_lat', String(latitude));
          sessionStorage.setItem('its_lng', String(longitude));
        } catch {
          // ignore
        }

        // Only populate selectedLocation on initial GPS acquisition; never yank user away while browsing
        if (!prevDev) {
          setSelectedLocation((prev) => {
            if (!prev || !prev.isCustom) {
              return {
                ...(prev || {}),
                lat: latitude,
                lng: longitude,
                isCustom: false,
              };
            }
            return prev;
          });
        }

        if (isLoggedIn) {
          const now = Date.now();
          const last = lastSavedCoordsRef.current;
          const timeElapsed = now - last.time;
          const distMeters =
            last.lat != null && last.lng != null
              ? haversineMeters(last.lat, last.lng, latitude, longitude)
              : Infinity;

          if (last.lat == null || distMeters >= 50 || timeElapsed >= 60000) {
            lastSavedCoordsRef.current = { lat: latitude, lng: longitude, time: now };
            syncLocationWithBackend(latitude, longitude);
          }
        }
      },
      (err) => {
        if (err.code === 1) {
          setPermissionState('denied');
        }
      },
      { enableHighAccuracy: true, maximumAge: 15000, timeout: 15000 }
    );

    watchIdRef.current = watchId;

    return () => {
      if (watchIdRef.current !== null) {
        navigator.geolocation.clearWatch(watchIdRef.current);
        watchIdRef.current = null;
      }
    };
  }, [isLoggedIn, syncLocationWithBackend]);

  const selectLocation = useCallback(({ lat, lng, label }) => {
    const newLoc = {
      lat,
      lng,
      label: label || `${lat.toFixed(4)}, ${lng.toFixed(4)}`,
      isCustom: true,
    };
    setSelectedLocation(newLoc);
    setRecenterNonce((n) => n + 1);
    try {
      sessionStorage.setItem('its_selected_loc', JSON.stringify(newLoc));
    } catch {
      // ignore
    }
  }, []);

  const resetToDeviceLocation = useCallback(() => {
    try {
      sessionStorage.removeItem('its_selected_loc');
    } catch {
      // ignore
    }
    const devLoc = deviceLocationRef.current;
    if (devLoc) {
      setSelectedLocation({
        lat: devLoc.lat,
        lng: devLoc.lng,
        label: devLoc.locality || `${devLoc.lat.toFixed(4)}, ${devLoc.lng.toFixed(4)}`,
        isCustom: false,
      });
    }
    setRecenterNonce((n) => n + 1);
    requestDeviceLocation(true).catch(() => {
      // error handled inside requestDeviceLocation
    });
  }, [requestDeviceLocation]);

  const clearLocationError = useCallback(() => {
    setLocationError(null);
  }, []);

  const value = {
    deviceLocation,
    selectedLocation,
    recenterNonce,
    isLocating,
    locationError,
    permissionState,
    isLocationPromptOpen,
    openLocationPrompt,
    closeLocationPrompt,
    requestDeviceLocation,
    selectLocation,
    resetToDeviceLocation,
    clearLocationError,
  };

  return (
    <LocationContext.Provider value={value}>
      {children}
    </LocationContext.Provider>
  );
}

export function useAppLocation() {
  const context = useContext(LocationContext);
  if (!context) {
    throw new Error('useAppLocation must be used within a LocationProvider');
  }
  return context;
}

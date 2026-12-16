/**
 * Shared frontend media helpers:
 * - Video URL / data-URI detection for consistent rendering across cards and galleries
 * - Client-side image downscaling/compression before inline base64 fallback (avoids 16 MB MongoDB BSON limit)
 * - Lightweight video keyframe capture when cloud video upload is unavailable
 */

export function isVideoMediaUrl(url) {
  if (!url || typeof url !== 'string') return false;
  const trimmed = url.trim();
  if (trimmed.startsWith('data:video/')) return true;
  if (/\/video\/upload\//i.test(trimmed)) return true;
  return /\.(mp4|webm|ogg|mov|m4v)(\?|#|$)/i.test(trimmed);
}

export function readFileAsDataUrl(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(reader.result);
    reader.onerror = () => reject(reader.error || new Error('Failed to read file'));
    reader.readAsDataURL(file);
  });
}

export async function compressImageFileToDataUrl(file, maxDimension = 1280, quality = 0.82) {
  if (!file || !file.type?.startsWith('image/')) {
    return readFileAsDataUrl(file);
  }

  let objectUrl = null;
  try {
    objectUrl = URL.createObjectURL(file);
    const img = await new Promise((resolve, reject) => {
      const el = new Image();
      el.onload = () => resolve(el);
      el.onerror = reject;
      el.src = objectUrl;
    });

    const width = img.naturalWidth || img.width;
    const height = img.naturalHeight || img.height;
    if (!width || !height) {
      return readFileAsDataUrl(file);
    }

    const scale = Math.min(1, maxDimension / Math.max(width, height));
    const targetW = Math.max(1, Math.round(width * scale));
    const targetH = Math.max(1, Math.round(height * scale));

    const canvas = document.createElement('canvas');
    canvas.width = targetW;
    canvas.height = targetH;
    const ctx = canvas.getContext('2d');
    if (!ctx) {
      return readFileAsDataUrl(file);
    }
    ctx.drawImage(img, 0, 0, targetW, targetH);

    // Keep original PNG for tiny synthetic/lossless inputs only if already small, else JPEG
    const outMime = file.size < 250 * 1024 && file.type === 'image/png' ? 'image/png' : 'image/jpeg';
    return canvas.toDataURL(outMime, quality);
  } catch {
    return readFileAsDataUrl(file);
  } finally {
    if (objectUrl) URL.revokeObjectURL(objectUrl);
  }
}

export async function captureVideoThumbnailDataUrl(file, maxDimension = 1280, quality = 0.8) {
  let objectUrl = null;
  try {
    objectUrl = URL.createObjectURL(file);
    const video = document.createElement('video');
    video.preload = 'metadata';
    video.muted = true;
    video.playsInline = true;
    video.src = objectUrl;

    await new Promise((resolve, reject) => {
      const timer = setTimeout(() => reject(new Error('Video metadata timeout')), 5000);
      video.onloadeddata = () => {
        clearTimeout(timer);
        resolve();
      };
      video.onerror = () => {
        clearTimeout(timer);
        reject(new Error('Unsupported video codec'));
      };
    });

    if (Number.isFinite(video.duration) && video.duration > 0.5) {
      video.currentTime = Math.min(0.5, video.duration / 2);
      await new Promise((resolve) => {
        const timer = setTimeout(resolve, 1500);
        video.onseeked = () => {
          clearTimeout(timer);
          resolve();
        };
      });
    }

    const width = video.videoWidth;
    const height = video.videoHeight;
    if (!width || !height) return null;

    const scale = Math.min(1, maxDimension / Math.max(width, height));
    const canvas = document.createElement('canvas');
    canvas.width = Math.max(1, Math.round(width * scale));
    canvas.height = Math.max(1, Math.round(height * scale));
    const ctx = canvas.getContext('2d');
    if (!ctx) return null;
    ctx.drawImage(video, 0, 0, canvas.width, canvas.height);
    return canvas.toDataURL('image/jpeg', quality);
  } catch {
    return null;
  } finally {
    if (objectUrl) URL.revokeObjectURL(objectUrl);
  }
}

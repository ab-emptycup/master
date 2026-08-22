import type { Rect, Point } from '../shared/geometry';

function loadImage(dataUrl: string): Promise<HTMLImageElement> {
  return new Promise((resolve, reject) => {
    const img = new Image();
    img.onload = () => resolve(img);
    img.onerror = reject;
    img.src = dataUrl;
  });
}

function scaleRect(
  r: Rect,
  sx: number,
  sy: number,
): { x: number; y: number; width: number; height: number } {
  return {
    x: r.x * sx,
    y: r.y * sy,
    width: r.width * sx,
    height: r.height * sy,
  };
}

export async function compositeCapture(
  screenshotDataUrl: string,
  elementRect: Rect,
  pointerPosition: Point,
  viewportWidth: number,
  viewportHeight: number,
): Promise<Blob> {
  const img = await loadImage(screenshotDataUrl);
  const canvas = document.createElement('canvas');
  canvas.width = img.width;
  canvas.height = img.height;
  const ctx = canvas.getContext('2d')!;

  ctx.drawImage(img, 0, 0);

  const sx = img.width / viewportWidth;
  const sy = img.height / viewportHeight;

  // Element outline
  const r = scaleRect(elementRect, sx, sy);
  ctx.fillStyle = 'rgba(59, 130, 246, 0.1)';
  ctx.fillRect(r.x, r.y, r.width, r.height);
  ctx.strokeStyle = 'rgba(59, 130, 246, 0.8)';
  ctx.lineWidth = 2 * Math.sqrt(sx * sy);
  ctx.strokeRect(r.x, r.y, r.width, r.height);

  // Pointer marker (bullseye)
  const px = pointerPosition.x * sx;
  const py = pointerPosition.y * sy;
  const markerSize = 8 * Math.sqrt(sx * sy);

  ctx.beginPath();
  ctx.arc(px, py, markerSize, 0, Math.PI * 2);
  ctx.fillStyle = 'rgba(239, 68, 68, 0.8)';
  ctx.fill();
  ctx.strokeStyle = 'white';
  ctx.lineWidth = 2;
  ctx.stroke();

  ctx.beginPath();
  ctx.arc(px, py, markerSize / 3, 0, Math.PI * 2);
  ctx.fillStyle = 'white';
  ctx.fill();

  return new Promise<Blob>((resolve) =>
    canvas.toBlob((blob) => resolve(blob!), 'image/png'),
  );
}

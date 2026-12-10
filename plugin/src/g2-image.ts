import { zlibSync } from 'fflate';

const PNG_SIGNATURE = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]);

export function luminance(red: number, green: number, blue: number): number {
  return 0.2126 * red + 0.7152 * green + 0.0722 * blue;
}

function pngChunk(type: string, data: Uint8Array): Uint8Array {
  const chunk = new Uint8Array(data.length + 12);
  const header = new DataView(chunk.buffer);
  header.setUint32(0, data.length);
  for (let i = 0; i < 4; i++) chunk[4 + i] = type.charCodeAt(i);
  chunk.set(data, 8);
  let crc = 0xffffffff;
  for (let i = 4; i < chunk.length - 4; i++) {
    crc ^= chunk[i];
    for (let bit = 0; bit < 8; bit++) crc = (crc >>> 1) ^ (crc & 1 ? 0xedb88320 : 0);
  }
  header.setUint32(chunk.length - 4, crc ^ 0xffffffff);
  return chunk;
}

export function g2ImageUrl(width: number, height: number, rgba?: Uint8ClampedArray): string {
  const stride = 1 + Math.ceil(width / 2);
  const scanlines = new Uint8Array(height * stride);
  if (rgba) {
    for (let y = 0; y < height; y++) {
      for (let x = 0; x < width; x++) {
        const i = (y * width + x) * 4;
        // One PNG filter byte per row, then two 4-bit samples per byte, left pixel first.
        const level = Math.round(luminance(rgba[i], rgba[i + 1], rgba[i + 2]) * rgba[i + 3] / (255 * 17));
        scanlines[y * stride + 1 + (x >> 1)] |= x & 1 ? level : level << 4;
      }
    }
  }
  const header = new Uint8Array(13);
  const dimensions = new DataView(header.buffer);
  dimensions.setUint32(0, width);
  dimensions.setUint32(4, height);
  header[8] = 4;
  header[9] = 0; // Grayscale without alpha. Pixels at level zero are unlit on G2.
  const parts = [PNG_SIGNATURE, pngChunk('IHDR', header), pngChunk('IDAT', zlibSync(scanlines, { level: 3 })),
    pngChunk('IEND', new Uint8Array())];
  return 'data:image/png;base64,' + btoa(parts.map(part => String.fromCharCode(...part)).join(''));
}

export function isG2Png(bytes: Uint8Array, width: number, height: number): boolean {
  if (bytes.length < 33 || !PNG_SIGNATURE.every((byte, i) => bytes[i] === byte)) return false;
  const header = new DataView(bytes.buffer, bytes.byteOffset, bytes.byteLength);
  return header.getUint32(8) === 13 && header.getUint32(12) === 0x49484452
    && header.getUint32(16) === width && header.getUint32(20) === height
    && bytes[24] === 4 && bytes[25] === 0;
}

import type { NextConfig } from 'next';

const nextConfig: NextConfig = {
  turbopack: {
    root: __dirname
  },
  async rewrites() {
    const apiBase = (process.env.NEXT_PUBLIC_MANIMIND_API_BASE_URL ||
      process.env.MANIMIND_API_BASE_URL || 'http://127.0.0.1:8000').replace(/\/+$/, '');
    return [
      {
        source: '/api/:path*',
        destination: `${apiBase}/api/:path*`
      },
      {
        source: '/outputs/:path*',
        destination: `${apiBase}/outputs/:path*`
      }
    ];
  }
};

export default nextConfig;

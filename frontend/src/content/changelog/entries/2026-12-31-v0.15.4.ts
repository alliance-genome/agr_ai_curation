import type { ChangelogEntry } from '../types';

const entry: ChangelogEntry = {
  id: '2026-12-31-v0.15.4',
  version: '0.15.4',
  date: 'December 31, 2026',
  title: 'Document Source Files Listing Fix After Manual PDF Supplement Uploads',
  sections: [
    {
      heading: 'Fixes',
      bullets: [
        'Documents Library (View Details -> Files): Listing available ABC files for a paper no longer fails after manually uploading local PDF supplements.',
      ],
    },
    {
      heading: 'Under The Hood',
      bullets: [
        'Skipped local manual PDF supplement job entries (upload_mode="local_pdfx" with explicit null provider_file_id) when scanning historical provider observations while preserving strict metadata validation for malformed or provider-sourced entries.',
      ],
    },
  ],
};

export default entry;

import { readFile } from 'node:fs/promises'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'
import { describe, expect, it } from 'vitest'
import manifest from '../../../package.json'

const frontendRoot = join(__dirname, '../../..')
const pdfJsVersion = manifest.devDependencies['pdfjs-dist']

const importFreshFile = async (path: string) => {
  const url = pathToFileURL(path)
  url.searchParams.set('testRun', `${Date.now()}-${Math.random()}`)
  return import(url.href)
}

describe('PDF.js compatibility assets', () => {
  it.each(['build/pdf.mjs', 'build/pdf.worker.mjs', 'web/pdf_viewer.mjs', 'web/pdf_viewer.css'])(
    'serves the pinned distribution copy of %s',
    async (asset) => {
      const vendored = await readFile(join(frontendRoot, 'public/pdfjs', asset))
      const upstream = await readFile(join(frontendRoot, 'node_modules/pdfjs-dist/legacy', asset))
      expect(vendored.equals(upstream)).toBe(true)
    },
  )

  it('starts the embedded viewer with PDF scripting disabled', async () => {
    const shell = await readFile(join(frontendRoot, 'public/pdfjs/web/viewer.html'), 'utf8')
    document.body.innerHTML = new DOMParser().parseFromString(shell, 'text/html').body.innerHTML
    try {
      await importFreshFile(join(frontendRoot, 'public/pdfjs/web/viewer.mjs'))
      expect(window.PDFViewerApplication?.pdfViewer).toHaveProperty('enableScripting', false)
    } finally {
      delete window.PDFViewerApplication
      document.body.replaceChildren()
    }
  })

  it('exports the worker handler for same-thread rendering', async () => {
    const worker = await importFreshFile(join(frontendRoot, 'public/pdfjs/build/pdf.worker.mjs'))
    expect(typeof worker.WorkerMessageHandler).toBe('function')
  })

  it('uses cache-busted viewer entrypoints for the HTML shell, modules, and worker', async () => {
    const viewerHtml = await readFile(join(frontendRoot, 'public/pdfjs/web/viewer.html'), 'utf8')
    const viewerModule = await readFile(join(frontendRoot, 'public/pdfjs/web/viewer.mjs'), 'utf8')
    const viewerTypes = await readFile(join(frontendRoot, 'src/components/pdfViewer/pdfViewerTypes.ts'), 'utf8')

    expect(viewerTypes).toContain(`/pdfjs/web/viewer.html?v=${pdfJsVersion}`)
    expect(viewerHtml).toContain(`./viewer.mjs?v=${pdfJsVersion}`)
    expect(viewerModule).toContain(`../build/pdf.mjs?v=${pdfJsVersion}`)
    expect(viewerModule).toContain(`./pdf_viewer.mjs?v=${pdfJsVersion}`)
    expect(viewerModule).toContain(`../build/pdf.worker.mjs?v=${pdfJsVersion}`)
  })
})

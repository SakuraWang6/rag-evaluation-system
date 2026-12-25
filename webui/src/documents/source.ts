export async function downloadDocumentSource(sourceUrl: string, filename: string): Promise<void> {
  const response = await fetch(sourceUrl)
  if (!response.ok) throw new Error(`download failed (${response.status})`)
  const objectUrl = URL.createObjectURL(await response.blob())
  try {
    const link = document.createElement('a')
    link.href = objectUrl
    link.download = filename
    link.style.display = 'none'
    document.body.append(link)
    link.click()
    link.remove()
  } finally {
    window.setTimeout(() => URL.revokeObjectURL(objectUrl), 0)
  }
}

export async function loadNativeDocumentHtml(nativeUrl: string): Promise<string> {
  const response = await fetch(nativeUrl)
  if (!response.ok) throw new Error(`native document failed (${response.status})`)
  return response.text()
}

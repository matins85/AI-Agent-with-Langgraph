export function SettingsPage() {
  return (
    <div style={{ overflow: 'auto', height: '100%' }}>
      <div style={{ maxWidth: 680, margin: '0 auto', padding: '40px 32px' }}>
        <div style={{ marginBottom: 28 }}>
          <h1>Settings</h1>
          <div style={{ marginTop: 6, color: 'var(--text-secondary)' }}>
            Your preferences and defaults.
          </div>
        </div>

        <div className="box" style={{ padding: 20 }}>
          <div style={{ color: 'var(--text-secondary)', fontSize: 14 }}>
            Settings UI will live here. User preferences load from <code>/accounts/me</code>.
          </div>
        </div>
      </div>
    </div>
  )
}

# SDD Orchestrator Web UI

## Orca-Inspired Design

This interface applies design patterns from [Orca v1.4.274](https://github.com/stablyai/orca) while maintaining zero external dependencies.

### Key Patterns Adopted

1. **Session Grouping by Attention State**
   - Attention-required sessions shown first with ⚠ indicator
   - Active work sessions in middle with ▶ indicator  
   - Stale observations collapsed by default with ○ indicator
   - Visual health indicators with pulsing animations

2. **Time-Based Urgency**
   - Normal: Green accent color
   - Warning (<40% time remaining): Amber color
   - Critical (<20% or exceeded): Red with bold weight
   - Tooltips show remaining time

3. **Visual Status Indicators**
   - 8px colored dots show session state at a glance
   - Active: Pulsing green
   - Attention: Pulsing amber
   - Stale: Gray (no pulse)

4. **Information Density**
   - Compact metric cards with clear hierarchy
   - Scannable session rows with hover effects
   - Expandable details for deeper information
   - Loading states with skeleton animations

### Implementation

**Zero Dependencies:**
- Pure vanilla JavaScript (no frameworks)
- CSS with custom properties (no preprocessors)
- Python stdlib HTTP server (no Node.js)

**Browser Support:**
- Modern browsers with ES6+ support
- CSS Grid and Custom Properties required
- No polyfills included

### File Structure

```
operator_ui/
├── index.html      (74 lines - minimal semantic HTML)
├── app.js          (658 lines - DOM manipulation, API, Orca patterns)
├── style.css       (1,273 lines - expanded from 10, fully commented)
└── README.md       (this file)
```

### Orca Attribution

Adapted concepts from Orca v1.4.274:
- `CrewRowView.tsx` → Session row rendering
- `CrewRowDetails.tsx` → Expandable session details
- `crew-party-status.ts` → Attention categorization
- `orchestration-fleet-attention.ts` → Health logic (Python backend)

See `../third_party/orca/` for full license and attribution.

### Development

**CSS Organization:**
- Design system tokens at top
- Component styles grouped logically
- Orca patterns clearly commented
- Responsive breakpoints at end

**JavaScript Organization:**
- Utility functions first (node, duration, date)
- Orca patterns (sessionHealth, groupSessionsByAttention)
- Render functions for each panel
- Event handlers and initialization

**Testing:**
To test UI improvements:
```bash
cd ~/Documents/AI/sdd-orchestrator
python3 sdd web
# Open the displayed URL in browser
```

### Performance

**3-Second Polling:**
- Lightweight state updates
- 200ms delay before showing loading indicator
- Incremental DOM updates (no full re-render)
- Preserved scroll positions and open/closed states

**Loading States:**
- Skeleton animations for empty states
- Pulsing dot during API calls
- Smooth transitions between states

### Browser Console

No errors should appear. If you see:
- CORS errors → Check token in URL
- 401 errors → Token expired, refresh page with new URL
- 503 errors → Controller state unavailable

### Future Considerations

**When external dependencies become allowed:**
- Consider Preact for reactive updates
- Add esbuild for minification
- Use CSS modules for scoping

**Current constraints:**
- Must work without build step
- Must work without npm/pnpm
- Must work on corporate-restricted networks

function syncExpiryMutualExclusion(changedField) {
  var expEl = document.getElementById('exp_lt');
  var daysEl = document.getElementById('closing_days');
  var msgEl = document.getElementById('expiryConflictMsg');
  if (!expEl || !daysEl || !msgEl) return;

  var hasExp = (expEl.value || '').trim() !== '';
  var hasDays = (daysEl.value || '').trim() !== '';

  if (hasExp && hasDays) {
    if (changedField === 'closing_days') {
      expEl.value = '';
      hasExp = false;
    } else {
      daysEl.value = '';
      hasDays = false;
    }
    msgEl.textContent = 'Only one expiry filter can be active at a time: clear the active field to switch.';
    msgEl.style.display = 'block';
  } else if (!changedField && msgEl.textContent.trim() === '') {
    msgEl.style.display = 'none';
  }

  if (hasExp) {
    daysEl.disabled = true;
    daysEl.title = 'Clear Expiry Before date to enter Closing Within Days.';
    expEl.disabled = false;
    expEl.title = '';
  } else if (hasDays) {
    expEl.disabled = true;
    expEl.title = 'Clear Closing Within Days to select an Expiry Before date.';
    daysEl.disabled = false;
    daysEl.title = '';
  } else {
    expEl.disabled = false;
    daysEl.disabled = false;
    expEl.title = '';
    daysEl.title = '';
    if (!changedField) {
      msgEl.style.display = 'none';
    } else {
      msgEl.style.display = 'none';
      msgEl.textContent = '';
    }
  }
}

function toggleSiteDropdown() {
  var panel = document.getElementById('ddPanel');
  if (panel) panel.classList.toggle('collapsed');
}

function updateCount() {
  var boxes = document.querySelectorAll('input[name="selected_sites"]:checked');
  var countEl = document.getElementById('selCount');
  if (countEl) countEl.textContent = boxes.length;
}

function setAllSites(checked) {
  var boxes = document.querySelectorAll('input[name="selected_sites"]');
  boxes.forEach(function (b) { b.checked = checked; });
  updateCount();
}

function filterSites() {
  var filterEl = document.getElementById('siteFilter');
  if (!filterEl) return;
  var q = (filterEl.value || '').toLowerCase();
  document.querySelectorAll('.site-option').forEach(function (el) {
    var hay = el.getAttribute('data-search') || '';
    el.style.display = hay.indexOf(q) !== -1 ? 'flex' : 'none';
  });
}

function updatePortalScopeSummary() {
  var box = document.querySelector('.portal-multi-box');
  var summaryEl = document.getElementById('portalScopeSummary');
  if (!box || !summaryEl) return;
  var total = parseInt(box.getAttribute('data-total') || '0', 10);
  var checked = box.querySelectorAll('input[name="source"]:checked').length;
  if (checked === 0) {
    summaryEl.textContent = 'All ' + total + ' portals (leave unchecked for all)';
  } else {
    summaryEl.textContent = checked + ' of ' + total + ' portal' + (total === 1 ? '' : 's') + ' selected';
  }
}

function setAllPortalScope(checked) {
  document.querySelectorAll('.portal-multi-box input[name="source"]').forEach(function (b) {
    b.checked = checked;
  });
  updatePortalScopeSummary();
}

function filterPortalScope() {
  var filterEl = document.getElementById('portalScopeSearch');
  if (!filterEl) return;
  var q = (filterEl.value || '').toLowerCase();
  document.querySelectorAll('.portal-multi-option').forEach(function (el) {
    var hay = el.getAttribute('data-search') || '';
    el.style.display = hay.indexOf(q) !== -1 ? 'flex' : 'none';
  });
}

document.addEventListener('DOMContentLoaded', function () {
  syncExpiryMutualExclusion();

  var splashEl = document.querySelector('[data-redirect-url]');
  if (splashEl) {
    var targetUrl = splashEl.getAttribute('data-redirect-url');
    var delayMs = parseInt(splashEl.getAttribute('data-redirect-delay') || '900', 10);
    if (targetUrl) {
      window.setTimeout(function () {
        window.location.replace(targetUrl);
      }, isNaN(delayMs) ? 900 : delayMs);
    }
  }
});

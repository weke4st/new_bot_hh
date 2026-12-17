import {
  AdminUserItem,
  AdminUsersListResponse,
  ApplicationDetail,
  ApplicationPagination,
  BotStatus,
  LogEntry,
  Period,
  RegisterResult,
  RegistrationMode,
  SettingsData,
  StatsSummary,
} from "./types";

const API_BASE = "/api";

// Discard credentials left by the former JWT client.
localStorage.removeItem("hh_bot_token");
function getHeaders(): HeadersInit {
  return {"Content-Type": "application/json", "X-HH-Panel": "1"};
}

// ═══════════════════════════════════════════════════════════════════════════
// SaaS Authentication & User Profile
// ═══════════════════════════════════════════════════════════════════════════

export async function fetchAuthConfig(): Promise<{ registration_mode: RegistrationMode }> {
  const res = await fetch(`${API_BASE}/auth/config`);
  if (!res.ok) return { registration_mode: "request" };
  return res.json();
}

export async function loginUser(email: string, password: string): Promise<{ user: any }> {
  const res = await fetch(`${API_BASE}/auth/login`, {
    method: "POST",
    headers: getHeaders(),
    body: JSON.stringify({ email, password }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || "Неверный логин или пароль");
  }
  const data = await res.json();

  return data;
}

export async function registerUser(
  email: string,
  password: string,
  full_name = "",
  note = "",
  bootstrap = ""
): Promise<RegisterResult> {
  const res = await fetch(`${API_BASE}/auth/register`, {
    method: "POST",
    headers: getHeaders(),
    body: JSON.stringify({ email, password, full_name, note, bootstrap }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || "Ошибка регистрации");
  }
  const data: RegisterResult = await res.json();

  return data;
}

export async function fetchCurrentUser(): Promise<any> {
  const res = await fetch(`${API_BASE}/auth/me`, {
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error("Требуется авторизация");
  return res.json();
}

export async function logoutUser(): Promise<void> {
  const result = await fetch(`${API_BASE}/auth/logout`, {
    method: "POST",
    headers: getHeaders(),
  });
  if (!result.ok) throw new Error("Сеанс не завершён");
  localStorage.removeItem("hh_bot_token");
}

// ═══════════════════════════════════════════════════════════════════════════
// HH.ru Web Login Wizard
// ═══════════════════════════════════════════════════════════════════════════

export async function startHHLogin(phone: string, proxy_url?: string): Promise<{ status: string; message: string }> {
  const res = await fetch(`${API_BASE}/hh/login/start`, {
    method: "POST",
    headers: getHeaders(),
    body: JSON.stringify({ phone, proxy_url }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || "Ошибка отправки СМС");
  }
  return res.json();
}

export async function verifyHHCode(code: string): Promise<{ status: string; message: string; resumes: any[] }> {
  const res = await fetch(`${API_BASE}/hh/login/verify`, {
    method: "POST",
    headers: getHeaders(),
    body: JSON.stringify({ code }),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || "Ошибка проверки кода");
  }
  return res.json();
}

export async function cancelHHLogin(): Promise<void> {
  await fetch(`${API_BASE}/hh/login/cancel`, {
    method: "POST",
    headers: getHeaders(),
  }).catch(() => {});
}

export async function updateUserSettings(data: any): Promise<any> {
  const res = await fetch(`${API_BASE}/user/settings`, {
    method: "POST",
    headers: getHeaders(),
    body: JSON.stringify(data),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    if (Array.isArray(err.detail)) {
      throw new Error("Проверьте фильтры. Можно указать до 30 навыков и 30 стоп-слов, до 90 символов на фразу.");
    }
    throw new Error(err.detail || "Ошибка сохранения настроек");
  }
  return res.json();
}

export async function toggleUserBot(): Promise<{ success: boolean; message: string }> {
  const res = await fetch(`${API_BASE}/user/bot/toggle`, {
    method: "POST",
    headers: getHeaders(),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || "Ошибка запуска бота");
  }
  return res.json();
}

export async function resetUserVacancies(): Promise<{ success: boolean; message: string }> {
  const res = await fetch(`${API_BASE}/user/vacancies/reset`, {
    method: "POST",
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error("Ошибка сброса вакансий");
  return res.json();
}

export async function fetchStats(period: Period = "7d"): Promise<StatsSummary> {
  const res = await fetch(`${API_BASE}/stats?period=${period}`, {
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error("Failed to load statistics");
  return res.json();
}

export async function fetchApplications(
  status = "",
  page = 1,
  limit = 20
): Promise<ApplicationPagination> {
  const params = new URLSearchParams({
    page: String(page),
    limit: String(limit),
  });
  if (status) params.append("status", status);

  const res = await fetch(`${API_BASE}/applications?${params.toString()}`, {
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error("Failed to load applications");
  return res.json();
}

export async function fetchApplicationDetail(id: number): Promise<ApplicationDetail> {
  const res = await fetch(`${API_BASE}/applications/${id}`, {
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error(`Failed to load application #${id}`);
  return res.json();
}

export async function retryApplication(id: number): Promise<{ success: boolean; message: string }> {
  const res = await fetch(`${API_BASE}/applications/${id}/retry`, {
    method: "POST",
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error(`Failed to retry application #${id}`);
  return res.json();
}

export async function fetchSettings(): Promise<SettingsData> {
  const res = await fetch(`${API_BASE}/settings`, {
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error("Failed to load settings");
  return res.json();
}

export async function updateSettings(data: Partial<SettingsData>): Promise<SettingsData> {
  const res = await fetch(`${API_BASE}/settings`, {
    method: "PUT",
    headers: getHeaders(),
    body: JSON.stringify(data),
  });
  if (!res.ok) throw new Error("Failed to update settings");
  return res.json();
}

export async function fetchResume(): Promise<{ text: string; updated_at: string | null }> {
  const res = await fetch(`${API_BASE}/resume`, {
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error("Failed to load resume");
  return res.json();
}

export async function updateResume(text: string): Promise<void> {
  const res = await fetch(`${API_BASE}/resume`, {
    method: "PUT",
    headers: getHeaders(),
    body: JSON.stringify({ text }),
  });
  if (!res.ok) throw new Error("Failed to save resume");
}

export async function fetchBotStatus(): Promise<BotStatus> {
  const res = await fetch(`${API_BASE}/bot/status`, {
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error("Failed to load bot status");
  return res.json();
}

export async function startBot(): Promise<void> {
  const res = await fetch(`${API_BASE}/bot/start`, {
    method: "POST",
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error("Failed to start bot");
}

export async function stopBot(): Promise<void> {
  const res = await fetch(`${API_BASE}/bot/stop`, {
    method: "POST",
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error("Failed to stop bot");
}

export async function fetchLogs(limit = 100): Promise<{ logs: LogEntry[]; total: number }> {
  const res = await fetch(`${API_BASE}/logs?limit=${limit}`, {
    headers: getHeaders(),
  });
  if (!res.ok) throw new Error("Failed to fetch logs");
  return res.json();
}

// ═══════════════════════════════════════════════════════════════════════════
// Admin Panel API
// ═══════════════════════════════════════════════════════════════════════════

async function adminRequest<T>(path: string, method = "GET", body?: unknown): Promise<T> {
  const res = await fetch(`${API_BASE}${path}`, {
    method,
    headers: getHeaders(),
    ...(body !== undefined ? { body: JSON.stringify(body) } : {}),
  });
  if (!res.ok) {
    const err = await res.json().catch(() => ({}));
    throw new Error(err.detail || "Ошибка административного запроса");
  }
  return res.json();
}

export async function fetchAdminUsers(): Promise<AdminUsersListResponse> {
  return adminRequest<AdminUsersListResponse>("/admin/users");
}

export async function adminCreateUser(payload: {
  email: string;
  password: string;
  full_name: string;
  is_admin: boolean;
}): Promise<AdminUserItem> {
  return adminRequest<AdminUserItem>("/admin/users", "POST", payload);
}

export async function adminApproveUser(userId: number): Promise<{ success: boolean; message: string }> {
  return adminRequest(`/admin/users/${userId}/approve`, "POST");
}

export async function adminRejectUser(userId: number): Promise<{ success: boolean; message: string }> {
  return adminRequest(`/admin/users/${userId}/reject`, "POST");
}

export async function adminToggleUserActive(userId: number): Promise<{ success: boolean; message: string }> {
  return adminRequest(`/admin/users/${userId}/toggle-active`, "POST");
}

export async function adminStopUserBot(userId: number): Promise<{ success: boolean; message: string }> {
  return adminRequest(`/admin/users/${userId}/stop-bot`, "POST");
}

export async function adminResetUserPassword(
  userId: number,
  password: string
): Promise<{ success: boolean; message: string }> {
  return adminRequest(`/admin/users/${userId}/reset-password`, "POST", { password });
}

export async function adminDeleteUser(userId: number): Promise<{ success: boolean; message: string }> {
  return adminRequest(`/admin/users/${userId}`, "DELETE");
}

export async function adminUpdateSettings(
  allow_registration_requests: boolean
): Promise<{ success: boolean; message: string }> {
  return adminRequest("/admin/settings", "PUT", { allow_registration_requests });
}

export async function suggestRoles(query: string): Promise<string[]> {
  const res = await fetch(`${API_BASE}/search/suggest`, {
    method: "POST", headers: getHeaders(), body: JSON.stringify({query}),
  });
  const result = await res.json();
  if (!res.ok) throw new Error(result.detail || "Ошибка подбора должностей");
  return result.roles;
}

export async function screeningStats(period: string): Promise<import("./types").ScreeningStats> {
  const res = await fetch(`${API_BASE}/search/stats?period=${period}`, {headers: getHeaders()});
  if (!res.ok) throw new Error("Ошибка загрузки статистики");
  return res.json();
}

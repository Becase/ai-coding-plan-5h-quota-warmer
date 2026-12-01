package main

import (
	"encoding/json"
	"reflect"
	"testing"
	"time"
)

func TestPausedProviderSchedules(t *testing.T) {
	cfg := defaultConfig()
	cfg.Schedules = []Schedule{{ID: "global", At: "05:30"}}
	cfg.Accounts = []Account{
		{Provider: "paused-global", Paused: true},
		{Provider: "paused-personal", Paused: true, Schedules: []Schedule{{ID: "personal", At: "04:30"}}},
		{Provider: "active"},
	}
	original := cloneConfig(cfg)
	now := time.Date(2026, 11, 30, 0, 0, 0, 0, time.FixedZone("CST", 8*3600))
	index, next, ok := nextAccountScheduledRun(cfg, now)
	if !ok || index != 2 || next.ID != "global" {
		t.Fatalf("paused provider entered next scheduled run: %d %+v %v", index, next, ok)
	}
	if accounts := accountsScheduledAt(cfg, next.Time); len(accounts) != 1 || accounts[0].Provider != "active" {
		t.Fatalf("paused provider entered due accounts: %+v", accounts)
	}
	groups := nextRuns(cfg, now)
	if len(groups) != 3 || !groups[0].Paused || !groups[1].Paused || len(groups[0].Runs) != 0 || len(groups[1].Runs) != 0 || groups[2].Paused || len(groups[2].Runs) != 1 {
		t.Fatalf("status did not retain paused providers without schedules: %+v", groups)
	}
	if !reflect.DeepEqual(cfg, original) {
		t.Fatal("pause removed the original schedule configuration")
	}
	cfg.Accounts[2].Paused = true
	if _, _, ok := nextAccountScheduledRun(cfg, now); ok || len(accountsScheduledAt(cfg, next.Time)) != 0 {
		t.Fatal("all-paused configuration still scheduled a warmup")
	}
	cfg.Accounts[1].Paused = false
	index, next, ok = nextAccountScheduledRun(cfg, now)
	if !ok || index != 1 || next.ID != "personal" || next.At != "04:30" {
		t.Fatal("resume did not restore the provider's personal schedule")
	}
}

func TestProviderPausePersistsAndManualWarmupRemainsAvailable(t *testing.T) {
	acct := cpaTarget("codex")
	acct.Paused = true
	acct.Schedules = []Schedule{{ID: "personal", At: "04:30"}}
	host := &fakeCPAHost{accounts: []cpaAccount{{ID: acct.AuthID, Provider: acct.CPAProvider}}}
	dir := t.TempDir()
	app := registerTestPlugin(t, host, dir)
	cfg := app.server.warmer.currentConfig()
	cfg.Accounts = []Account{acct}
	raw, _ := json.Marshal(cfg)
	prefix := "/v0/management/plugins/" + pluginID + "/api/"
	response := app.handle(managementRequest{Method: "PUT", Path: prefix + "config", Body: raw})
	if response.StatusCode != 200 {
		t.Fatalf("pause save failed: %s", response.Body)
	}
	var saved struct {
		Config Config `json:"config"`
		Error  string `json:"config_persist_error"`
	}
	if err := json.Unmarshal(response.Body, &saved); err != nil || saved.Error != "" || !saved.Config.Accounts[0].Paused {
		t.Fatalf("pause was not persisted: %s", response.Body)
	}
	app.Close()
	reloaded := registerTestPlugin(t, host, dir)
	current := reloaded.server.warmer.currentConfig()
	if !current.Accounts[0].Paused || !reflect.DeepEqual(current.Accounts[0].Schedules, acct.Schedules) || !reflect.DeepEqual(current.Schedules, cfg.Schedules) {
		t.Fatal("restart lost pause or changed the schedule configuration")
	}
	status := reloaded.server.warmer.Status()
	if len(status.Schedules) != 1 || !status.Schedules[0].Paused || len(status.Schedules[0].Runs) != 0 {
		t.Fatal("paused provider disappeared from status or exposed its schedule")
	}
	// Cover both a healthy account and an aggregate error left by an old request.
	for _, transient := range []bool{false, true} {
		host.mu.Lock()
		host.accounts[0].Unavailable = transient
		host.accounts[0].Status = "active"
		if transient {
			host.accounts[0].Status = "error"
		}
		host.mu.Unlock()
		for _, paused := range []bool{true, false} {
			current = reloaded.server.warmer.currentConfig()
			current.Accounts[0].Paused = paused
			raw, _ = json.Marshal(current)
			response = reloaded.handle(managementRequest{Method: "PUT", Path: prefix + "config", Body: raw})
			if response.StatusCode != 200 {
				t.Fatalf("pause/resume save failed: %s", response.Body)
			}
			for _, body := range []string{"{}", `{"provider":"` + acct.Provider + `"}`} {
				response = reloaded.handle(managementRequest{Method: "POST", Path: prefix + "run", Body: []byte(body)})
				var run struct {
					Results []warmResult `json:"results"`
				}
				if err := json.Unmarshal(response.Body, &run); err != nil || response.StatusCode != 200 || len(run.Results) != 1 || !run.Results[0].Success || run.Results[0].Source != "manual" {
					t.Fatalf("pause/resume blocked manual warmup: %s", response.Body)
				}
			}
			account := reloaded.server.warmer.currentConfig().Accounts[0]
			if account.Paused != paused || account.AuthID != acct.AuthID || account.CPAProvider != acct.CPAProvider {
				t.Fatal("pause/resume or manual warmup changed the account binding/state")
			}
		}
	}
	if len(host.calls) != 8 {
		t.Fatal("manual warmup executed the wrong number of requests")
	}
}

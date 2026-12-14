"""
Jamie — Instruction Leader Dashboard
─────────────────────────────────────
Team-by-team overview: headcount, tiers, tenure, BUC/PT composition, meetings.
"""

import streamlit as st
import pandas as pd
import numpy as np
import psycopg2
import plotly.graph_objects as go
from datetime import date
import os
import requests
import base64


def render_app(config):

    # ── Custom CSS ────────────────────────────────────────────────────────────
    st.markdown("""
    <style>
    @import url('https://fonts.googleapis.com/css2?family=Source+Serif+4:wght@400;600;700&family=DM+Sans:wght@300;400;500;600;700&display=swap');
    html, body, [class*="css"] { font-family: 'DM Sans', sans-serif; }
    [data-testid="stSidebar"] { background: #f8f9fb !important; border-right: 1px solid #e2e8f0; }
    h1, h2, h3 { font-family: 'Source Serif 4', serif !important; color: #1e293b !important; }
    [data-testid="metric-container"] {
        background: #f8f9fb; border: 1px solid #e2e8f0; border-radius: 10px; padding: 16px 20px;
    }
    [data-testid="metric-container"] label {
        color: #64748b !important; font-size: 0.75rem !important;
        letter-spacing: 0.1em; text-transform: uppercase; font-weight: 600;
    }
    [data-testid="metric-container"] [data-testid="stMetricValue"] {
        color: #1e293b !important; font-size: 1.9rem !important;
        font-family: 'Source Serif 4', serif !important;
    }
    [data-testid="stDataFrame"] { border: 1px solid #e2e8f0; border-radius: 8px; }
    hr { border-color: #e2e8f0 !important; }
    .section-label {
        font-family: 'DM Sans', sans-serif; font-size: 0.7rem; font-weight: 600;
        letter-spacing: 0.15em; text-transform: uppercase; color: #94a3b8; margin-bottom: 4px;
    }
    .section-title {
        font-family: 'Source Serif 4', serif; font-size: 1.6rem;
        color: #1e293b; margin-bottom: 16px;
    }
    #MainMenu {visibility: hidden;} footer {visibility: hidden;} header {visibility: hidden;}
    </style>
    """, unsafe_allow_html=True)

    # ── Redshift connection ──────────────────────────────────────────────────
    def get_redshift_connection():
        creds = st.secrets["redshift"]
        if "rs_conn" not in st.session_state or st.session_state.rs_conn.closed:
            st.session_state.rs_conn = psycopg2.connect(
                host=creds["host"], port=int(creds["port"]),
                dbname=creds["database"], user=creds["user"], password=creds["password"],
            )
        return st.session_state.rs_conn

    @st.cache_data(ttl=3600)
    def load_team_data():
        query = """
        SELECT DISTINCT
            e1.id AS tutor_id,
            t_users.first_name||' '||t_users.last_name AS tutor,
            t_users.email AS tutor_email,
            m_users.first_name||' '||m_users.last_name AS manager,
            date(e1.hire_date) AS hire_date,
            tiers.name AS tier,
            e1.delivery_target,
            CASE WHEN e1.delivery_target < 30 THEN 'Adjunct' ELSE 'Professional' END AS tutor_type,
            CASE WHEN e1.tier_id = 1 THEN TRUE ELSE FALSE END AS buc_only,
            CASE WHEN e1.tier_id > 1 AND bp.brand_id = 42 THEN TRUE ELSE FALSE END AS buc_and_pt,
            CASE WHEN e1.tier_id > 1 AND bp.brand_id IS NULL THEN TRUE ELSE FALSE END AS pt_only
        FROM dw.employees e1
            JOIN dw.team_members ON team_members.member_id = e1.id
            JOIN dw.teams ON teams.id = team_members.team_id
            JOIN dw.users t_users ON e1.user_id = t_users.id
            JOIN dw.employees e2 ON e2.id = teams.manager_id
            JOIN dw.users m_users ON e2.user_id = m_users.id
            JOIN dw.tiers ON e1.tier_id = tiers.id
            LEFT JOIN orbit_stitch.brand_permissions bp
                ON (bp.user_id = t_users.id AND bp.brand_id = 42
                    AND bp._sdc_deleted_at IS NULL)
        WHERE e1.type = 'Tutor' AND e1.end_date IS NULL
            AND e1.tier_id IS NOT NULL AND t_users.title = 'Tutor'
        ORDER BY 1
        """
        conn = get_redshift_connection()
        df = pd.read_sql(query, conn)
        today = pd.Timestamp(date.today())
        df["hire_date"] = pd.to_datetime(df["hire_date"])
        df["tenure_days"] = (today - df["hire_date"]).dt.days
        df["tenure_years"] = (df["tenure_days"] / 365.25).round(1)
        df["brand_composition"] = np.where(
            df["buc_only"], "BUC Only",
            np.where(df["buc_and_pt"], "BUC & PT", "PT Only")
        )
        return df

    @st.cache_data(ttl=3600)
    def load_delivery_by_type():
        """Projected delivery vs target over the next 3 weeks, by test prep type,
        BUC and tier.

        test_prep_type follows subject 383 (SAT Math) and 384 (SAT Reading and
        Writing) only -- it does NOT count ACT/PSAT section certs or whole-test
        certs, so it will not reconcile with the FL dashboards' certification
        category. BUC uses tier_id = 1, matching the BUC / PT Split page.
        dw.skills is LEFT JOINed so a tutor with no skill rows is counted as
        Academics Only rather than dropped from the counts.
        """
        query = """
        WITH tutor_delivery AS (
            SELECT
                e1.id AS tutor_id,
                t_users.first_name||' '||t_users.last_name AS tutor,
                m_users.first_name||' '||m_users.last_name AS manager,
                DATE(e1.hire_date) AS hire_date,
                tiers.name AS tier,
                SUM(tutor_capacity.instruction_actual) AS delivery,
                SUM(tutor_capacity.instruction_target) AS delivery_target,
                CASE WHEN e1.tier_id = 1 THEN TRUE ELSE FALSE END AS buc,
                CASE
                    WHEN MAX(CASE WHEN skills.subject_id = 383 THEN 1 ELSE 0 END) = 1
                     AND MAX(CASE WHEN skills.subject_id = 384 THEN 1 ELSE 0 END) = 1
                        THEN 'Full Test Prep'
                    WHEN MAX(CASE WHEN skills.subject_id = 383 THEN 1 ELSE 0 END) = 1
                        THEN 'Math Only Test Prep'
                    WHEN MAX(CASE WHEN skills.subject_id = 384 THEN 1 ELSE 0 END) = 1
                        THEN 'ELA Only Test Prep'
                    ELSE 'Academics Only'
                END AS test_prep_type
            FROM dw.employees e1
                JOIN dw.team_members ON team_members.member_id = e1.id
                JOIN dw.teams ON teams.id = team_members.team_id
                JOIN dw.users t_users ON e1.user_id = t_users.id
                JOIN dw.employees e2 ON e2.id = teams.manager_id
                JOIN dw.users m_users ON e2.user_id = m_users.id
                JOIN dw.tiers ON e1.tier_id = tiers.id
                LEFT JOIN dw.skills ON skills.tutor_id = e1.id
                JOIN rp_bi.tutor_capacity
                    ON rp_bi.tutor_capacity.employee_id = e1.id
            WHERE 1=1
                AND e1.end_date IS NULL
                AND e1.hire_date < current_date - 30
                AND e1.type = 'Tutor'
                AND e1.tier_id IS NOT NULL
                AND t_users.title = 'Tutor'
                AND rp_bi.tutor_capacity.first_day_of_week_sunday_start
                        >= DATE_TRUNC('week',(CURRENT_DATE+1))::DATE - 1
                AND rp_bi.tutor_capacity.first_day_of_week_sunday_start
                        <  DATE_TRUNC('week',(CURRENT_DATE+1))::DATE + 20
            GROUP BY e1.id, tutor, manager, e1.hire_date, tiers.name, e1.tier_id
        )
        SELECT
            test_prep_type,
            buc,
            tier,
            COUNT(DISTINCT tutor_id) AS tutor_count,
            AVG(delivery / NULLIF(delivery_target, 0) * 100.0) AS average_delivery
        FROM tutor_delivery
        GROUP BY test_prep_type, buc, tier
        ORDER BY test_prep_type, buc, tier
        """
        conn = get_redshift_connection()
        df_dt = pd.read_sql(query, conn)
        df_dt["average_delivery"] = pd.to_numeric(df_dt["average_delivery"], errors="coerce")
        df_dt["tutor_count"] = pd.to_numeric(df_dt["tutor_count"], errors="coerce").fillna(0).astype(int)
        return df_dt

    @st.cache_data(ttl=3600)
    def load_meeting_data(lookback_months=24):
        today = date.today()
        day_end = today.strftime("%Y-%m-%d")
        day_start = (today - pd.DateOffset(months=lookback_months)).strftime("%Y-%m-%d")
        query = f"""
        WITH time_period AS (
          SELECT '{day_start}'::date AS day_start, '{day_end}'::date AS day_end
        ),
        cte_group_meetings AS (
            SELECT e_tutor.id as tutor_id,
                   count(distinct s.id) as attended_meetings
            FROM dw.courses c
                JOIN dw.sessions s ON s.course_id = c.id
                JOIN dw.attendances a ON s.id = a.session_id
                JOIN dw.enrollments e ON e.id = a.enrollment_id
                JOIN dw.employees e_tutor ON e.enrollee_id = e_tutor.id
                LEFT JOIN dw.users tutor ON e_tutor.user_id = tutor.id
            WHERE c.brand_id = 24 AND a.attended IS TRUE
                AND s.starts_at BETWEEN (SELECT day_start FROM time_period)
                    AND (SELECT day_end FROM time_period)
            GROUP BY tutor_id
        ),
        cte_1on1_meetings AS (
            SELECT s.supervisor_id as fl_id, e_tutor.id as tutor_id,
                   count(distinct s.id) as attended_meetings,
                   sum(s.duration)/60.0 as meeting_hours,
                   max(s.starts_at) as last_attended_1on1
            FROM dw.courses c
                JOIN dw.sessions s ON s.course_id = c.id
                JOIN dw.attendances a ON s.id = a.session_id
                JOIN dw.enrollments e ON e.id = a.enrollment_id
                JOIN dw.employees e_tutor ON e.enrollee_id = e_tutor.id
            WHERE c.brand_id = 25
                AND s.starts_at BETWEEN (SELECT day_start FROM time_period)
                    AND (SELECT day_end FROM time_period)
                AND a.attended IS TRUE
            GROUP BY s.supervisor_id, e_tutor.id
        )
        SELECT
            fl.first_name||' '||fl.last_name as faculty_leader,
            tutor.first_name||' '||tutor.last_name as tutor,
            CASE WHEN e_tutor.delivery_target < 30 THEN 'Adjunct' ELSE 'Professional' END AS tutor_type,
            e_tutor.hire_date,
            cte_1on1_meetings.attended_meetings AS attended_1on1_meetings,
            cte_1on1_meetings.meeting_hours AS "1on1_meeting_hours",
            cte_1on1_meetings.last_attended_1on1,
            cte_group_meetings.attended_meetings AS attended_group_meetings,
            next_mtg.next_1on1
        FROM dw.employees e_tutor
            LEFT JOIN dw.users tutor ON e_tutor.user_id = tutor.id
            JOIN dw.team_members ON e_tutor.id = team_members.member_id
            JOIN dw.teams ON team_members.team_id = teams.id
            JOIN dw.employees e_fl ON e_fl.id = teams.manager_id
            JOIN dw.users fl ON e_fl.user_id = fl.id
            LEFT JOIN cte_1on1_meetings
                ON (cte_1on1_meetings.fl_id = e_fl.id
                AND cte_1on1_meetings.tutor_id = e_tutor.id)
            LEFT JOIN cte_group_meetings
                ON cte_group_meetings.tutor_id = e_tutor.id
        LEFT JOIN (
            SELECT s2.supervisor_id AS fl_id, e_t2.id AS tutor_id,
                   MIN(s2.starts_at) AS next_1on1
            FROM dw.courses c2
                JOIN dw.sessions s2 ON s2.course_id = c2.id
                JOIN dw.attendances a2 ON a2.session_id = s2.id
                JOIN dw.enrollments e2 ON e2.id = a2.enrollment_id
                JOIN dw.employees e_t2 ON e2.enrollee_id = e_t2.id
            WHERE c2.brand_id = 25
                AND s2.starts_at >= CURRENT_DATE
            GROUP BY s2.supervisor_id, e_t2.id
        ) next_mtg ON (next_mtg.fl_id = e_fl.id AND next_mtg.tutor_id = e_tutor.id)
        WHERE e_tutor.end_date IS NULL
            AND e_tutor.delivery_target > 0
            AND e_tutor.type = 'Tutor'
            AND e_tutor.tier_id >= 1
            AND tutor.title = 'Tutor'
        """
        conn = get_redshift_connection()
        df = pd.read_sql(query, conn)
        df["hire_date"] = pd.to_datetime(df["hire_date"])
        df["last_attended_1on1"] = pd.to_datetime(df["last_attended_1on1"])
        df["1on1_meeting_hours"] = pd.to_numeric(df["1on1_meeting_hours"], errors="coerce").round(1)
        df["attended_1on1_meetings"] = df["attended_1on1_meetings"].fillna(0).astype(int)
        df["attended_group_meetings"] = df["attended_group_meetings"].fillna(0).astype(int)
        df["next_1on1"] = pd.to_datetime(df["next_1on1"], errors="coerce")
        df["days_since_last_1on1"] = np.nan
        mask = df["last_attended_1on1"].notna()
        df.loc[mask, "days_since_last_1on1"] = (pd.Timestamp.now() - df.loc[mask, "last_attended_1on1"]).dt.days
        return df


    @st.cache_data(ttl=3600)
    @st.cache_data(ttl=3600)
    def load_prep_time(lookback_weeks=12):
        today = date.today()
        from datetime import timedelta
        # Exclude the current in-progress week entirely
        current_week_sunday = today - timedelta(days=(today.weekday() + 1) % 7)
        day_end = current_week_sunday - timedelta(days=1)  # last Saturday before this week
        day_start = day_end - timedelta(weeks=lookback_weeks) + timedelta(days=1)
        query = f"""
        WITH time_period AS (
          SELECT '{day_start.strftime("%Y-%m-%d")}'::date AS day_start,
                 '{day_end.strftime("%Y-%m-%d")}'::date AS day_end
        ),
        cte_prep1 AS (
            SELECT employees.id AS tutor_id, sessions.starts_at,
                brands.name AS category,
                CASE WHEN sessions.attendances_attended_count = 0
                    THEN 'Unattended Session' ELSE 'Attended Session' END AS type,
                sessions.duration/60.0 AS duration_hours,
                dates.first_day_of_week_sunday_start AS week_of
            FROM dw.sessions
                JOIN rp_bi.dates ON (DATEPART(year,sessions.starts_at) = dates.year
                    AND DATEPART(month,sessions.starts_at) = dates.month
                    AND DATEPART(day,sessions.starts_at) = dates.day)
                JOIN dw.courses ON sessions.course_id = courses.id
                JOIN dw.brands ON courses.brand_id = brands.id
                JOIN dw.employees ON sessions.supervisor_id = employees.id
            WHERE dates.first_day_of_week_sunday_start >= (SELECT day_start FROM time_period)
                AND dates.first_day_of_week_sunday_start <= (SELECT day_end FROM time_period)
            UNION
            SELECT employees.id AS tutor_id, events.starts_at,
                events.category AS category,
                replace(events.type,'Event::','') AS type,
                events.duration/60.0 AS duration_hours,
                dates.first_day_of_week_sunday_start AS week_of
            FROM dw.events
                JOIN rp_bi.dates ON (DATEPART(year,events.starts_at) = dates.year
                    AND DATEPART(month,events.starts_at) = dates.month
                    AND DATEPART(day,events.starts_at) = dates.day)
                JOIN dw.employees ON (events.attendee_id = employees.id
                    AND events.attendee_type = 'Employee')
            WHERE dates.first_day_of_week_sunday_start >= (SELECT day_start FROM time_period)
                AND dates.first_day_of_week_sunday_start <= (SELECT day_end FROM time_period)
                AND events.category IN ('Session Preparation', 'Email or Slack Communication')
        ),
        cte_prep2 AS (
            SELECT cte_prep1.tutor_id, cte_prep1.week_of,
                CASE WHEN cte_prep1.type = 'PrepTime' THEN SUM(cte_prep1.duration_hours) END AS session_and_email_prep,
                CASE WHEN cte_prep1.type = 'Unattended Session' THEN SUM(cte_prep1.duration_hours) END AS unattended_sessions,
                CASE WHEN cte_prep1.type = 'Attended Session' THEN SUM(cte_prep1.duration_hours) END AS attended_sessions
            FROM cte_prep1 GROUP BY cte_prep1.tutor_id, cte_prep1.week_of, cte_prep1.type
        )
        SELECT DISTINCT employees.id AS tutor_id,
            tutor_users.first_name||' '||tutor_users.last_name AS tutor_name,
            tiers.name AS tier,
            manager_users.first_name||' '||manager_users.last_name AS fl,
            date(employees.hire_date) AS hire_date,
            employees.delivery_target,
            cte_prep2.week_of,
            MAX(cte_prep2.attended_sessions) AS attended_sessions,
            MAX(cte_prep2.session_and_email_prep) AS session_and_email_prep,
            MAX(cte_prep2.unattended_sessions) AS unattended_sessions
        FROM dw.employees
            JOIN dw.users tutor_users ON employees.user_id = tutor_users.id
            JOIN dw.tiers ON employees.tier_id = tiers.id
            JOIN dw.team_members ON employees.id = team_members.member_id
            JOIN dw.teams ON team_members.team_id = teams.id
            JOIN dw.employees managers ON teams.manager_id = managers.id
            JOIN dw.users manager_users ON managers.user_id = manager_users.id
            LEFT JOIN cte_prep2 ON employees.id = cte_prep2.tutor_id
        WHERE employees.end_date IS NULL AND employees.delivery_target > 0
            AND employees.type = 'Tutor' AND tutor_users.title = 'Tutor'
        GROUP BY employees.id, tutor_name, tiers.name, fl, employees.hire_date,
                 employees.delivery_target, cte_prep2.week_of
        ORDER BY tutor_name
        """
        conn = get_redshift_connection()
        df = pd.read_sql(query, conn)
        df["week_of"] = pd.to_datetime(df["week_of"], errors="coerce")
        for col in ["attended_sessions", "session_and_email_prep", "unattended_sessions"]:
            df[col] = pd.to_numeric(df[col], errors="coerce").fillna(0)
        return df

    def load_restricted_data():
        today = date.today()
        lookback_start = (today - pd.DateOffset(years=1)).strftime("%Y-%m-%d")
        query = f"""
        WITH cte_employee_with_histories AS (
            SELECT
                item_id AS employee_id,
                CASE WHEN histories.updated_by_type = 'Employee'
                     THEN histories.updated_by_id ELSE NULL END AS updated_by_employee_id,
                CASE WHEN histories.value = 'Restricted' THEN True ELSE False END AS restricted,
                histories.created_at AS status_starts_at,
                histories.id AS history_id
            FROM dw.histories
            JOIN dw.employees ON histories.item_id = employees.id
            WHERE employees.end_date IS NULL
                AND item_type = 'Employee' AND attr = 'tutor_type'
        ),
        cte_employee_wo_history AS (
            SELECT id AS employee_id, -1 AS updated_by_employee_id,
                CASE WHEN employees.tutor_type = 'Restricted' THEN True ELSE False END AS restricted,
                employees.created_at AS status_starts_at,
                -1 AS history_id
            FROM dw.employees
            WHERE employees.end_date IS NULL
                AND id NOT IN (SELECT DISTINCT employee_id FROM cte_employee_with_histories)
        ),
        cte_all_histories AS (
            SELECT * FROM cte_employee_with_histories
            UNION
            SELECT * FROM cte_employee_wo_history
        ),
        cte_last_restricted AS (
            SELECT
                cte_all_histories.employee_id,
                cte_all_histories.updated_by_employee_id,
                CASE
                    WHEN cte_all_histories.employee_id = cte_all_histories.updated_by_employee_id THEN 'Tutor'
                    WHEN cte_all_histories.updated_by_employee_id = -1 THEN 'Never Changed'
                    ELSE 'Admin'
                END AS update_type,
                cte_all_histories.restricted,
                cte_all_histories.status_starts_at,
                CASE
                    WHEN LEAD(status_starts_at,1) OVER (PARTITION BY employee_id ORDER BY status_starts_at ASC, history_id ASC) IS NULL
                    THEN NULL
                    ELSE DATEADD(SECOND, -1, LEAD(status_starts_at,1) OVER (PARTITION BY employee_id ORDER BY status_starts_at ASC, history_id ASC))
                END AS status_ends_at,
                DATEDIFF(DAY, status_starts_at, status_ends_at) AS days_in_effect,
                CASE WHEN LEAD(status_starts_at,1) OVER (PARTITION BY employee_id ORDER BY status_starts_at ASC, history_id ASC) IS NULL
                    THEN 1 ELSE 0 END AS current_status_flag
            FROM cte_all_histories
            GROUP BY cte_all_histories.employee_id, cte_all_histories.updated_by_employee_id,
                     cte_all_histories.restricted, cte_all_histories.status_starts_at, cte_all_histories.history_id
        )
        SELECT
            cte_last_restricted.employee_id,
            users.first_name || ' ' || users.last_name AS employee_name,
            teams.name AS team,
            tiers.name AS tier,
            cte_last_restricted.updated_by_employee_id,
            updated_by_users.first_name || ' ' || updated_by_users.last_name AS updated_by_employee_name,
            cte_last_restricted.update_type,
            cte_last_restricted.restricted,
            cte_last_restricted.status_starts_at,
            cte_last_restricted.status_ends_at,
            cte_last_restricted.days_in_effect,
            cte_last_restricted.current_status_flag
        FROM cte_last_restricted
            JOIN dw.employees ON employees.id = cte_last_restricted.employee_id
            JOIN dw.users ON users.id = employees.user_id
            JOIN dw.tiers ON employees.tier_id = tiers.id
            LEFT JOIN dw.employees updated_by_employees
                ON updated_by_employees.id = cte_last_restricted.updated_by_employee_id
            LEFT JOIN dw.users updated_by_users
                ON updated_by_users.id = updated_by_employees.user_id
            JOIN dw.team_members ON team_members.member_id = employees.id
            JOIN dw.teams ON teams.id = team_members.team_id
        WHERE cte_last_restricted.restricted IS TRUE
            AND employees.end_date IS NULL
        GROUP BY cte_last_restricted.employee_id, employee_name, teams.name, tiers.name,
                 cte_last_restricted.updated_by_employee_id, updated_by_employee_name,
                 cte_last_restricted.update_type, cte_last_restricted.restricted,
                 cte_last_restricted.status_starts_at, cte_last_restricted.status_ends_at,
                 cte_last_restricted.days_in_effect, cte_last_restricted.current_status_flag
        HAVING status_starts_at >= '{lookback_start}'
            OR (status_ends_at IS NULL AND current_status_flag = 1)
            OR status_ends_at >= '{lookback_start}'
        """
        conn = get_redshift_connection()
        df = pd.read_sql(query, conn)
        df["status_starts_at"] = pd.to_datetime(df["status_starts_at"])
        df["status_ends_at"] = pd.to_datetime(df["status_ends_at"])
        df.loc[df["current_status_flag"] == 1, "days_in_effect"] = (
            pd.Timestamp.now() - df.loc[df["current_status_flag"] == 1, "status_starts_at"]
        ).dt.days
        return df

    @st.cache_data(ttl=3600)
    def load_dashboard_metrics():
        file = "Dashboard_Metrics.xlsx"
        if os.path.exists(file):
            # Read header row 0 to get date range from first column name
            raw = pd.read_excel(file, sheet_name="MonthlyMetricFullData", header=0, nrows=0)
            date_range_str = raw.columns[0] if len(raw.columns) > 0 else ""
            df = pd.read_excel(file, sheet_name="MonthlyMetricFullData", header=3)
            df.attrs["kpi_date_range"] = date_range_str
            return df
        return pd.DataFrame()

    @st.cache_data(ttl=3600)
    @st.cache_data(ttl=3600)
    def load_buc_rates():
        """Load tutor BUC/Instruction pay rates and departing flag from GitHub."""
        try:
            import requests, base64, io
            github_repo  = st.secrets["github"]["repo"]
            github_token = st.secrets["github"]["token"]
            ts   = int(pd.Timestamp.now().timestamp())
            url  = f"https://raw.githubusercontent.com/{github_repo}/main/data/buc_rates.csv?cb={ts}"
            resp = requests.get(url, headers={"Authorization": f"token {github_token}"}, timeout=30)
            resp.raise_for_status()
            return pd.read_csv(io.StringIO(resp.text))
        except Exception:
            return pd.DataFrame()

    def load_score_guarantee():
        token = st.secrets.get("github", {}).get("token", "")
        repo = st.secrets.get("github", {}).get("repo", "")
        path = "data/score_guarantee.csv"
        if not token or not repo:
            return pd.DataFrame()
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            return pd.DataFrame()
        import io
        decoded = base64.b64decode(r.json()["content"]).decode("utf-8")
        df = pd.read_csv(io.StringIO(decoded))
        return df

    @st.cache_data(ttl=3600)
    def load_sg_sessions():
        token = st.secrets.get("github", {}).get("token", "")
        repo = st.secrets.get("github", {}).get("repo", "")
        path = "data/score_guarantee_sessions.csv"
        if not token or not repo:
            return pd.DataFrame()
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            return pd.DataFrame()
        import io
        decoded = base64.b64decode(r.json()["content"]).decode("utf-8")
        return pd.read_csv(io.StringIO(decoded))

    def load_sg_notes():
        token = st.secrets.get("github", {}).get("token", "")
        repo = st.secrets.get("github", {}).get("repo", "")
        path = "data/score_guarantee_notes.csv"
        if not token or not repo:
            return pd.DataFrame(columns=["student_id", "note", "updated_at"])
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            return pd.DataFrame(columns=["student_id", "note", "updated_at"])
        import io
        decoded = base64.b64decode(r.json()["content"]).decode("utf-8")
        return pd.read_csv(io.StringIO(decoded))

    def load_sg_legend():
        token = st.secrets.get("github", {}).get("token", "")
        repo = st.secrets.get("github", {}).get("repo", "")
        path = "data/score_guarantee_legend.csv"
        if not token or not repo:
            return {}
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            return {}
        import io
        decoded = base64.b64decode(r.json()["content"]).decode("utf-8")
        df = pd.read_csv(io.StringIO(decoded))
        return dict(zip(df["color"], df["label"]))

    def save_sg_legend(legend_dict):
        token = st.secrets.get("github", {}).get("token", "")
        repo = st.secrets.get("github", {}).get("repo", "")
        path = "data/score_guarantee_legend.csv"
        if not token or not repo:
            return False
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
        df = pd.DataFrame([{"color": k, "label": v} for k, v in legend_dict.items()])
        csv_bytes = df.to_csv(index=False).encode("utf-8")
        encoded = base64.b64encode(csv_bytes).decode("utf-8")
        r = requests.get(url, headers=headers, timeout=15)
        payload = {
            "message": f"Update SG legend — {pd.Timestamp.now().strftime('%Y-%m-%d %H:%M')}",
            "content": encoded,
        }
        if r.status_code == 200:
            payload["sha"] = r.json().get("sha")
        r2 = requests.put(url, headers=headers, json=payload, timeout=30)
        return r2.status_code in (200, 201)

    def save_sg_notes(notes_df):
        token = st.secrets.get("github", {}).get("token", "")
        repo = st.secrets.get("github", {}).get("repo", "")
        path = "data/score_guarantee_notes.csv"
        if not token or not repo:
            return False
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
        csv_bytes = notes_df.to_csv(index=False).encode("utf-8")
        encoded = base64.b64encode(csv_bytes).decode("utf-8")
        # Get existing SHA
        r = requests.get(url, headers=headers, timeout=15)
        payload = {
            "message": f"Update SG notes — {pd.Timestamp.now().strftime('%Y-%m-%d %H:%M')}",
            "content": encoded,
        }
        if r.status_code == 200:
            payload["sha"] = r.json().get("sha")
        r2 = requests.put(url, headers=headers, json=payload, timeout=30)
        return r2.status_code in (200, 201)

    @st.cache_data(ttl=3600)
    def load_sg_exams():
        token = st.secrets.get("github", {}).get("token", "")
        repo = st.secrets.get("github", {}).get("repo", "")
        path = "data/score_guarantee_exams.csv"
        if not token or not repo:
            return pd.DataFrame()
        url = f"https://api.github.com/repos/{repo}/contents/{path}"
        headers = {"Authorization": f"token {token}", "Accept": "application/vnd.github.v3+json"}
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            return pd.DataFrame()
        import io
        decoded = base64.b64decode(r.json()["content"]).decode("utf-8")
        return pd.read_csv(io.StringIO(decoded))



    # ── Load data ─────────────────────────────────────────────────────────────
    try:
        df = load_team_data()
        df_meetings = load_meeting_data()
        df_prep = load_prep_time()
        df_restricted = load_restricted_data()
        df_kpi = load_dashboard_metrics()
    except Exception as e:
        st.error(f"Could not connect to Redshift: {e}")
        st.stop()

    managers = sorted(df["manager"].unique())

    # ── Sidebar ───────────────────────────────────────────────────────────────
    with st.sidebar:
        st.markdown(
            "<p style='font-family: Source Serif 4, serif; font-size:1.4rem; "
            "color:#1e293b; margin-bottom:0;'>Team Overview</p>"
            "<p style='color:#64748b; font-size:0.8rem; margin-top:0;'>Instruction Leader Dashboard</p>",
            unsafe_allow_html=True,
        )
        st.divider()

        excluded_managers = ["Katherine Marino", "Nikki Pencak"]
        excluded_teams = ["Team Marino", "Team Pencak"]
        selected_managers = [m for m in managers if m not in excluded_managers]

        st.divider()

        _page_options = [
            "👥 Team Counts",
            "📊 Tier Breakdown",
            "⏳ Tenure",
            "🔀 BUC / PT Split",
            "🎯 Delivery by Type",
            "🚫 Restricted Status",
            "📅 Meetings",
            "⏱️ Prep Time",
            "📈 KPI Comparison",
            "📋 Full Roster",
        ]
        page = st.radio("📂 Navigation", _page_options, index=0)

        st.divider()
        st.markdown(
            f"<p style='color:#64748b; font-size:0.75rem;'>"
            f"Data as of {date.today().strftime('%B %d, %Y')}<br>"
            f"Total active tutors: {len(df)}</p>",
            unsafe_allow_html=True,
        )

        if st.button("🔄 Refresh Data", use_container_width=True):
            st.cache_data.clear()
            st.rerun()



    # Load departing tutor list
    _departing_tutors = set()
    try:
        _buc_dep_df = load_buc_rates()
        if not _buc_dep_df.empty and "departing" in _buc_dep_df.columns:
            _departing_tutors = set(_buc_dep_df[_buc_dep_df["departing"] == 1]["tutor"].tolist())
    except Exception:
        pass

    # Filter
    filt = df[df["manager"].isin(selected_managers)].copy()
    df_restricted = df_restricted[~df_restricted["team"].isin(excluded_teams)]



        # ══════════════════════════════════════════════════════════════════════════
    # PAGE — TEAM COUNTS
    # ══════════════════════════════════════════════════════════════════════════
    if page == "👥 Team Counts":
        st.markdown(
            "<p class='section-label'>Team Size</p>"
            "<p class='section-title'>Headcount by Faculty Leader</p>",
            unsafe_allow_html=True,
        )

        team_summary = (
            filt.groupby("manager")
            .agg(
                total_tutors=("tutor_id", "count"),
                professional=("tutor_type", lambda x: (x == "Professional").sum()),
                adjunct=("tutor_type", lambda x: (x == "Adjunct").sum()),
                avg_delivery_target=("delivery_target", "mean"),
            )
            .reset_index()
            .rename(columns={"manager": "Faculty Leader"})
            .sort_values("total_tutors", ascending=False)
        )
        team_summary["avg_delivery_target"] = team_summary["avg_delivery_target"].round(1)

        col_chart, col_table = st.columns([1.3, 1])

        with col_chart:
            fig = go.Figure()
            fig.add_trace(go.Bar(
                x=team_summary["Faculty Leader"], y=team_summary["professional"],
                name="Professional", marker_color="#3b82f6",
                text=team_summary["professional"], textposition="inside",
                textfont=dict(size=13, color="white"),
            ))
            fig.add_trace(go.Bar(

                x=team_summary["Faculty Leader"], y=team_summary["adjunct"],
                name="Adjunct", marker_color="#94a3b8",
                text=team_summary["adjunct"], textposition="inside",
                textfont=dict(size=13, color="white"),
            ))
            fig.update_layout(
                barmode="stack", plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                font=dict(family="DM Sans", color="#475569"),
                legend=dict(orientation="h", y=1.08, x=0.5, xanchor="center", font=dict(size=12)),
                margin=dict(l=40, r=20, t=40, b=60),
                xaxis=dict(tickangle=-30, gridcolor="rgba(226,232,240,0.8)"),
                yaxis=dict(gridcolor="rgba(226,232,240,0.8)", title="Tutor Count"),
                height=400,
            )
            st.plotly_chart(fig, use_container_width=True)

        with col_table:
            st.dataframe(
                team_summary.rename(columns={
                    "total_tutors": "Total", "professional": "Professional",
                    "adjunct": "Adjunct", "avg_delivery_target": "Avg Del. Target",
                }),
                hide_index=True, use_container_width=True, height=400,
            )

    # ══════════════════════════════════════════════════════════════════════════
    # PAGE — TIER BREAKDOWN
    # ══════════════════════════════════════════════════════════════════════════
    elif page == "📊 Tier Breakdown":
        st.markdown(
            "<p class='section-label'>Tiers</p>"
            "<p class='section-title'>Tier Distribution by Team</p>",
            unsafe_allow_html=True,
        )

        tier_pivot = filt.groupby(["manager", "tier"]).size().reset_index(name="count")
        tier_order = filt["tier"].value_counts().index.tolist()
        tier_colors = {t: c for t, c in zip(tier_order,
            ["#3b82f6", "#8b5cf6", "#06b6d4", "#f59e0b", "#10b981",
             "#ef4444", "#ec4899", "#64748b", "#a78bfa", "#34d399"])}

        col_hbar, col_pies = st.columns([1.4, 1])

        with col_hbar:
            fig2 = go.Figure()
            for tier in tier_order:
                subset = tier_pivot[tier_pivot["tier"] == tier]
                fig2.add_trace(go.Bar(
                    y=subset["manager"], x=subset["count"], name=tier, orientation="h",
                    marker_color=tier_colors.get(tier, "#64748b"),
                    text=subset["count"], textposition="inside",
                    textfont=dict(size=12, color="white"),
                ))
            fig2.update_layout(
                barmode="stack", plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                font=dict(family="DM Sans", color="#475569"),
                legend=dict(orientation="h", y=-0.15, x=0.5, xanchor="center", font=dict(size=11)),
                margin=dict(l=10, r=20, t=20, b=60),
                xaxis=dict(gridcolor="rgba(226,232,240,0.8)", title="Tutor Count"),
                yaxis=dict(automargin=True),
                height=max(300, len(selected_managers) * 55 + 100),
            )
            st.plotly_chart(fig2, use_container_width=True)

        with col_pies:
            overall_tier = filt["tier"].value_counts().reset_index()
            overall_tier.columns = ["tier", "count"]
            fig_pie = go.Figure(go.Pie(
                labels=overall_tier["tier"], values=overall_tier["count"],
                marker=dict(colors=[tier_colors.get(t, "#64748b") for t in overall_tier["tier"]]),
                textinfo="label+percent", textfont=dict(size=12), hole=0.45,
            ))
            fig_pie.update_layout(
                title=dict(text="Overall Tier Mix", font=dict(size=14, color="#475569"),
                           x=0.5, xanchor="center"),
                plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                font=dict(family="DM Sans", color="#475569"),
                showlegend=False, margin=dict(l=10, r=10, t=40, b=10), height=350,
            )
            st.plotly_chart(fig_pie, use_container_width=True)

        tier_detail = (
            filt.pivot_table(index="manager", columns="tier", values="tutor_id",
                             aggfunc="count", fill_value=0)
            .reset_index().rename(columns={"manager": "Faculty Leader"})
        )
        tier_detail["Total"] = tier_detail.iloc[:, 1:].sum(axis=1)
        tier_detail = tier_detail.sort_values("Total", ascending=False)
        st.dataframe(tier_detail, hide_index=True, use_container_width=True)

    # ══════════════════════════════════════════════════════════════════════════
    # PAGE — TENURE
    # ══════════════════════════════════════════════════════════════════════════
    elif page == "⏳ Tenure":
        st.markdown(
            "<p class='section-label'>Tenure</p>"
            "<p class='section-title'>Team Tenure Analysis</p>",
            unsafe_allow_html=True,
        )

        tenure_stats = (
            filt.groupby("manager")["tenure_years"]
            .agg(["mean", "median", "min", "max", "count"])
            .reset_index()
            .rename(columns={"manager": "Faculty Leader", "mean": "Avg (yr)",
                              "median": "Median (yr)", "min": "Min (yr)",
                              "max": "Max (yr)", "count": "Tutors"})
            .sort_values("Avg (yr)", ascending=False)
        )
        for c in ["Avg (yr)", "Median (yr)", "Min (yr)", "Max (yr)"]:
            tenure_stats[c] = tenure_stats[c].round(1)

        col_box, col_stats = st.columns([1.3, 1])

        with col_box:
            fig3 = go.Figure()
            for mgr in tenure_stats["Faculty Leader"]:
                mgr_data = filt[filt["manager"] == mgr]["tenure_years"]
                fig3.add_trace(go.Box(
                    y=mgr_data, name=mgr, boxmean=True,
                    marker_color="#3b82f6", line_color="#2563eb",
                    fillcolor="rgba(59,130,246,0.12)",
                ))
            fig3.update_layout(
                plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                font=dict(family="DM Sans", color="#475569"),
                margin=dict(l=40, r=20, t=20, b=60),
                yaxis=dict(gridcolor="rgba(226,232,240,0.8)", title="Tenure (years)"),
                xaxis=dict(tickangle=-30), showlegend=False, height=420,
            )
            st.plotly_chart(fig3, use_container_width=True)

        with col_stats:
            st.dataframe(tenure_stats, hide_index=True, use_container_width=True, height=420)

        st.markdown("")
        fig_hist = go.Figure(go.Histogram(
            x=filt["tenure_years"], nbinsx=20, marker_color="#3b82f6", opacity=0.85,
        ))
        fig_hist.update_layout(
            title=dict(text="Tenure Distribution (All Filtered Tutors)",
                       font=dict(size=14, color="#475569"), x=0.5, xanchor="center"),
            plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
            font=dict(family="DM Sans", color="#475569"),
            xaxis=dict(title="Years", gridcolor="rgba(226,232,240,0.8)"),
            yaxis=dict(title="Count", gridcolor="rgba(226,232,240,0.8)"),
            margin=dict(l=40, r=20, t=50, b=40), height=300,
        )
        st.plotly_chart(fig_hist, use_container_width=True)

    # ══════════════════════════════════════════════════════════════════════════
    # PAGE — BUC / PT SPLIT
    # ══════════════════════════════════════════════════════════════════════════
    elif page == "🔀 BUC / PT Split":
        st.markdown(
            "<p class='section-label'>Brand Composition</p>"
            "<p class='section-title'>BUC vs. Private Tutoring Split</p>",
            unsafe_allow_html=True,
        )

        brand_colors = {"BUC Only": "#f59e0b", "BUC & PT": "#8b5cf6", "PT Only": "#10b981"}
        brand_pivot = filt.groupby(["manager", "brand_composition"]).size().reset_index(name="count")

        col_brand_chart, col_brand_table = st.columns([1.3, 1])

        with col_brand_chart:
            fig4 = go.Figure()
            for comp in ["BUC Only", "BUC & PT", "PT Only"]:
                subset = brand_pivot[brand_pivot["brand_composition"] == comp]
                fig4.add_trace(go.Bar(
                    x=subset["manager"], y=subset["count"], name=comp,
                    marker_color=brand_colors[comp],
                    text=subset["count"], textposition="inside",
                    textfont=dict(size=12, color="white"),
                ))
            fig4.update_layout(
                barmode="stack", plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                font=dict(family="DM Sans", color="#475569"),
                legend=dict(orientation="h", y=1.08, x=0.5, xanchor="center", font=dict(size=12)),
                margin=dict(l=40, r=20, t=40, b=60),
                xaxis=dict(tickangle=-30, gridcolor="rgba(226,232,240,0.8)"),
                yaxis=dict(gridcolor="rgba(226,232,240,0.8)", title="Tutor Count"),
                height=400,
            )
            st.plotly_chart(fig4, use_container_width=True)

        with col_brand_table:
            brand_detail = (
                filt.pivot_table(index="manager", columns="brand_composition",
                                 values="tutor_id", aggfunc="count", fill_value=0)
                .reset_index().rename(columns={"manager": "Faculty Leader"})
            )
            brand_detail["Total"] = brand_detail.iloc[:, 1:].sum(axis=1)
            brand_detail = brand_detail.sort_values("Total", ascending=False)
            st.dataframe(brand_detail, hide_index=True, use_container_width=True, height=400)

        st.markdown("")
        ov_brand = filt["brand_composition"].value_counts().reset_index()
        ov_brand.columns = ["brand_composition", "count"]
        c1, c2, c3 = st.columns([1, 1, 1])
        with c2:
            fig_donut = go.Figure(go.Pie(
                labels=ov_brand["brand_composition"], values=ov_brand["count"],
                marker=dict(colors=[brand_colors.get(b, "#64748b") for b in ov_brand["brand_composition"]]),
                textinfo="label+value+percent", textfont=dict(size=13), hole=0.5,
            ))
            fig_donut.update_layout(
                title=dict(text="Overall Brand Composition",
                           font=dict(size=14, color="#475569"), x=0.5, xanchor="center"),
                plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                font=dict(family="DM Sans", color="#475569"),
                showlegend=False, margin=dict(l=10, r=10, t=40, b=10), height=350,
            )
            st.plotly_chart(fig_donut, use_container_width=True)


    # ══════════════════════════════════════════════════════════════════════════
    # PAGE — DELIVERY BY TYPE
    # ══════════════════════════════════════════════════════════════════════════
    elif page == "🎯 Delivery by Type":
        st.markdown(
            "<p class='section-label'>Projected Delivery</p>"
            "<p class='section-title'>Delivery vs. Target by Test Prep Type, BUC and Tier</p>",
            unsafe_allow_html=True,
        )
        st.caption(
            "Next three weeks, from the current Sunday. Average delivery is the mean of each "
            "tutor's instruction actual over instruction target. Test prep type comes from "
            "SAT Math and SAT Reading and Writing certifications only, so it does not match "
            "the certification category on the FL dashboards. BUC is tier 1, matching the "
            "BUC / PT Split page. Tutors hired in the last 30 days are excluded."
        )

        dt = load_delivery_by_type()
        if dt.empty:
            st.info("No delivery data available for the next three weeks.")
        else:
            dt["BUC"] = np.where(dt["buc"], "BUC", "Non-BUC")

            c1, c2, c3 = st.columns(3)
            c1.metric("Tutors in scope", int(dt["tutor_count"].sum()))
            _wavg = (dt["average_delivery"] * dt["tutor_count"]).sum() / max(dt["tutor_count"].sum(), 1)
            c2.metric("Weighted avg delivery", f"{_wavg:.1f}%")
            c3.metric("Groups", len(dt))

            type_order = ["Full Test Prep", "Math Only Test Prep",
                          "ELA Only Test Prep", "Academics Only"]
            type_colors = {"Full Test Prep": "#10b981", "Math Only Test Prep": "#8b5cf6",
                           "ELA Only Test Prep": "#ec4899", "Academics Only": "#64748b"}

            col_chart, col_table = st.columns([1.3, 1])

            with col_chart:
                by_type = (dt.assign(_w=dt["average_delivery"] * dt["tutor_count"])
                             .groupby("test_prep_type")
                             .agg(tutors=("tutor_count", "sum"), _w=("_w", "sum"))
                             .reset_index())
                by_type["avg"] = by_type["_w"] / by_type["tutors"]
                by_type["_o"] = by_type["test_prep_type"].apply(
                    lambda x: type_order.index(x) if x in type_order else 99)
                by_type = by_type.sort_values("_o")

                fig_dt = go.Figure()
                fig_dt.add_trace(go.Bar(
                    x=by_type["test_prep_type"], y=by_type["avg"],
                    marker_color=[type_colors.get(t, "#64748b") for t in by_type["test_prep_type"]],
                    text=[f"{v:.0f}%" for v in by_type["avg"]], textposition="outside",
                    customdata=by_type["tutors"],
                    hovertemplate="%{x}<br>%{y:.1f}% of target<br>%{customdata} tutors<extra></extra>",
                ))
                fig_dt.add_hline(y=100, line_dash="dash", line_color="#94a3b8",
                                 annotation_text="target")
                fig_dt.update_layout(
                    plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                    font=dict(family="DM Sans", color="#475569"), showlegend=False,
                    margin=dict(l=40, r=20, t=30, b=60), height=380,
                    xaxis=dict(tickangle=-20, gridcolor="rgba(226,232,240,0.8)"),
                    yaxis=dict(title="Avg % of delivery target",
                               gridcolor="rgba(226,232,240,0.8)"),
                )
                st.plotly_chart(fig_dt, use_container_width=True)

            with col_table:
                show = (dt[["test_prep_type", "BUC", "tier", "tutor_count", "average_delivery"]]
                        .rename(columns={"test_prep_type": "Test Prep Type", "tier": "Tier",
                                         "tutor_count": "Tutors",
                                         "average_delivery": "Avg Delivery %"}))
                show["Avg Delivery %"] = show["Avg Delivery %"].round(1)
                st.dataframe(show, use_container_width=True, hide_index=True, height=380)

            st.download_button(
                "⬇️ Download as CSV",
                dt.to_csv(index=False).encode("utf-8"),
                file_name=f"delivery_by_type_{date.today():%Y-%m-%d}.csv",
                mime="text/csv",
            )

    # ══════════════════════════════════════════════════════════════════════════
    # PAGE — RESTRICTED STATUS
    # ══════════════════════════════════════════════════════════════════════════
    elif page == "🚫 Restricted Status":

        # ── Hide Departing filter — applies to ALL data on this page ──────────
        hide_departing = st.checkbox("🚪 Hide Departing Tutors", value=False, key="hide_departing_restr")
        if hide_departing and _departing_tutors:
            df_restricted = df_restricted[~df_restricted["employee_name"].isin(_departing_tutors)]

        restr_range_options = {
            "Past 2 Years": 24,
            "Past Year": 12,
            "Past 6 Months": 6,
            "Past 3 Months": 3,
            "Past Month": 1,
        }
        sel_restr_range = st.selectbox("Date Range", list(restr_range_options.keys()), index=1, key="restr_range")
        sel_restr_months = restr_range_options[sel_restr_range]

        restr_range_start = (pd.Timestamp.now() - pd.DateOffset(months=sel_restr_months)).strftime("%B %d, %Y")
        restr_range_end = date.today().strftime("%B %d, %Y")

        st.markdown(
            f"<p class='section-label'>Restricted Tutors</p>"
            f"<p class='section-title'>Current & Historical Restricted Status</p>"
            f"<p style='color:#64748b; font-size:0.82rem; margin-top:-12px;'>Showing data from {restr_range_start} to {restr_range_end}</p>",
            unsafe_allow_html=True,
        )

        # ── Repeat Restriction Alerts (always full data) ─────────────────────
        if not df_restricted.empty:
            today_r = pd.Timestamp.now()
            one_year_ago = today_r - pd.DateOffset(years=1)
            six_months_ago = today_r - pd.DateOffset(months=6)

            restr_full = df_restricted.copy()
            restr_full["status_starts_at"] = pd.to_datetime(restr_full["status_starts_at"], errors="coerce")

            # 3+ times in past year
            past_year = restr_full[restr_full["status_starts_at"] >= one_year_ago]
            year_counts = past_year.groupby(["employee_name", "team"]).size().reset_index(name="count")
            flagged_year = year_counts[year_counts["count"] >= 3].sort_values("employee_name")

            # 2+ times in past 6 months
            past_6mo = restr_full[restr_full["status_starts_at"] >= six_months_ago]
            mo6_counts = past_6mo.groupby(["employee_name", "team"]).size().reset_index(name="count")
            flagged_6mo = mo6_counts[mo6_counts["count"] >= 2].sort_values("employee_name")

            year_html = ""
            if len(flagged_year) > 0:
                items = ""
                for _, row in flagged_year.iterrows():
                    items += (
                        f"<div style='background:white; border:1px solid #fecaca; border-radius:6px; padding:8px 12px; margin:6px 0;'>"
                        f"<p style='color:#1e293b; font-weight:600; font-size:0.85rem; margin:0;'>{row['employee_name']}</p>"
                        f"<table style='width:100%; font-size:0.78rem; color:#64748b; margin-top:4px;'>"
                        f"<tr><td style='padding:1px 0;'>Team</td><td style='padding:1px 0; text-align:right; color:#1e293b;'>{row['team']}</td></tr>"
                        f"<tr><td style='padding:1px 0;'>Restrictions</td><td style='padding:1px 0; text-align:right; color:#991b1b; font-weight:600;'>{int(row['count'])}x in past year</td></tr>"
                        f"</table></div>"
                    )
                year_html = items

            mo6_html = ""
            if len(flagged_6mo) > 0:
                items = ""
                for _, row in flagged_6mo.iterrows():
                    items += (
                        f"<div style='background:white; border:1px solid #fde68a; border-radius:6px; padding:8px 12px; margin:6px 0;'>"
                        f"<p style='color:#1e293b; font-weight:600; font-size:0.85rem; margin:0;'>{row['employee_name']}</p>"
                        f"<table style='width:100%; font-size:0.78rem; color:#64748b; margin-top:4px;'>"
                        f"<tr><td style='padding:1px 0;'>Team</td><td style='padding:1px 0; text-align:right; color:#1e293b;'>{row['team']}</td></tr>"
                        f"<tr><td style='padding:1px 0;'>Restrictions</td><td style='padding:1px 0; text-align:right; color:#92400e; font-weight:600;'>{int(row['count'])}x in past 6 months</td></tr>"
                        f"</table></div>"
                    )
                mo6_html = items

            # Build flag sets for table
            flagged_year_names = set(flagged_year["employee_name"].tolist()) if len(flagged_year) > 0 else set()
            flagged_6mo_names = set(flagged_6mo["employee_name"].tolist()) if len(flagged_6mo) > 0 else set()

            if len(flagged_year) > 0 or len(flagged_6mo) > 0:
                ac1, ac2 = st.columns(2)
                with ac1:
                    with st.expander(f"🔴 3+ Restrictions in Past Year ({len(flagged_year)})", expanded=False):
                        if year_html:
                            st.markdown(year_html, unsafe_allow_html=True)
                        else:
                            st.success("No tutors with 3+ restrictions in the past year.")
                with ac2:
                    with st.expander(f"🟡 2+ Restrictions in Past 6 Months ({len(flagged_6mo)})", expanded=False):
                        if mo6_html:
                            st.markdown(mo6_html, unsafe_allow_html=True)
                        else:
                            st.success("No tutors with 2+ restrictions in the past 6 months.")
                st.markdown("")
        else:
            flagged_year_names = set()
            flagged_6mo_names = set()

        # ── Filter data by selected date range ───────────────────────────────
        restr_cutoff = pd.Timestamp.now() - pd.DateOffset(months=sel_restr_months)

        # Currently restricted tutors
        currently_restricted = df_restricted[df_restricted["current_status_flag"] == 1].copy()

        cr1, cr2, cr3 = st.columns(3)
        cr1.metric("Currently Restricted", len(currently_restricted))
        if len(currently_restricted) > 0:
            cr2.metric("Avg Days Restricted", f"{currently_restricted['days_in_effect'].mean():.0f}")
            cr3.metric("Max Days Restricted", f"{currently_restricted['days_in_effect'].max():.0f}")
        else:
            cr2.metric("Avg Days Restricted", "—")
            cr3.metric("Max Days Restricted", "—")

        st.markdown("")

        # Currently restricted by team
        if len(currently_restricted) > 0:
            st.markdown(
                "<p class='section-label'>Current</p>"
                "<p class='section-title'>Currently Restricted Tutors</p>",
                unsafe_allow_html=True,
            )

            team_restricted = (
                currently_restricted.groupby("team")
                .agg(
                    count=("employee_id", "count"),
                    avg_days=("days_in_effect", "mean"),
                    max_days=("days_in_effect", "max"),
                )
                .reset_index()
                .rename(columns={"team": "Team"})
                .sort_values("count", ascending=False)
            )
            team_restricted["avg_days"] = team_restricted["avg_days"].round(0).astype(int)
            team_restricted["max_days"] = team_restricted["max_days"].astype(int)

            col_rc, col_rt = st.columns([1.3, 1])

            with col_rc:
                fig_r = go.Figure()
                fig_r.add_trace(go.Bar(
                    x=team_restricted["Team"], y=team_restricted["count"],
                    marker_color="#ef4444",
                    text=team_restricted["count"], textposition="outside",
                    textfont=dict(size=13),
                ))
                fig_r.update_layout(
                    plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                    font=dict(family="DM Sans", color="#475569"),
                    margin=dict(l=40, r=20, t=20, b=60),
                    xaxis=dict(tickangle=-30, gridcolor="rgba(226,232,240,0.8)"),
                    yaxis=dict(gridcolor="rgba(226,232,240,0.8)", title="Restricted Tutors"),
                    height=350,
                )
                st.plotly_chart(fig_r, use_container_width=True)

            with col_rt:
                st.dataframe(
                    team_restricted.rename(columns={
                        "count": "Restricted", "avg_days": "Avg Days", "max_days": "Max Days",
                    }),
                    hide_index=True, use_container_width=True, height=350,
                )

                # Individual currently restricted detail
            st.markdown("")
            curr_display = (
                currently_restricted[["employee_name", "team", "tier", "update_type",
                                      "status_starts_at", "days_in_effect"]]
                .rename(columns={
                    "employee_name": "Tutor", "team": "Team", "tier": "Tier",
                    "update_type": "Set By", "status_starts_at": "Restricted Since",
                    "days_in_effect": "Days Restricted",
                })
                .sort_values("Tutor")
            )
            curr_display["Restricted Since"] = curr_display["Restricted Since"].dt.strftime("%Y-%m-%d")
            curr_display["Days Restricted"] = curr_display["Days Restricted"].astype(int)

            # Add flag column
            def get_restr_flag(name):
                if name in flagged_year_names:
                    return "🔴"
                elif name in flagged_6mo_names:
                    return "🟡"
                return ""
            curr_display.insert(0, "Flag", curr_display["Tutor"].apply(get_restr_flag))

            # Add departing flag from buc_rates
            try:
                _buc_dep = load_buc_rates()
                if not _buc_dep.empty and "departing" in _buc_dep.columns:
                    _dep_map = _buc_dep.set_index("tutor")["departing"].to_dict()
                    curr_display["Departing"] = curr_display["Tutor"].map(_dep_map).fillna(0).apply(
                        lambda x: "⚠️ Departing" if x == 1 else "")
                else:
                    curr_display["Departing"] = ""
            except Exception:
                curr_display["Departing"] = ""

            st.markdown(
                "<p style='font-size:0.78rem; color:#64748b; margin-bottom:8px;'>"
                "🔴 3+ restrictions in past year &nbsp;&nbsp;|&nbsp;&nbsp; "
                "🟡 2+ restrictions in past 6 months &nbsp;&nbsp;|&nbsp;&nbsp; "
                "⚠️ Departing = restricted due to departure</p>",
                unsafe_allow_html=True,
            )

            cf1, cf2, cf3 = st.columns([2, 2, 1])
            with cf1:
                curr_teams = sorted(curr_display["Team"].dropna().unique())
                sel_curr_team = st.multiselect("Filter by Team", curr_teams, key="curr_restr_team")
            with cf2:
                curr_tutors = sorted(curr_display["Tutor"].dropna().unique())
                sel_curr_tutor = st.multiselect("Filter by Tutor", curr_tutors, key="curr_restr_tutor")
            with cf3:
                show_flagged_curr = st.selectbox("Show", ["All", "All Flagged", "🔴 3+ / Year", "🟡 2+ / 6mo"], key="curr_flagged_only")
            if sel_curr_team:
                curr_display = curr_display[curr_display["Team"].isin(sel_curr_team)]
            if sel_curr_tutor:
                curr_display = curr_display[curr_display["Tutor"].isin(sel_curr_tutor)]
            if show_flagged_curr == "🔴 3+ / Year":
                curr_display = curr_display[curr_display["Flag"] == "🔴"]
            elif show_flagged_curr == "🟡 2+ / 6mo":
                curr_display = curr_display[curr_display["Flag"] == "🟡"]
            elif show_flagged_curr == "All Flagged":
                curr_display = curr_display[curr_display["Flag"] != ""]
            # Departing filter handled globally via sidebar

            st.dataframe(curr_display, hide_index=True, use_container_width=True)

        else:
            st.success("No tutors are currently on restricted status.")

        # Historical restricted status (filtered by date range)
        st.markdown("")
        st.markdown(
            "<p class='section-label'>History</p>"
            "<p class='section-title'>Restricted Status History</p>",
            unsafe_allow_html=True,
        )

        hist_all = df_restricted.copy()
        hist_all["status_starts_at"] = pd.to_datetime(hist_all["status_starts_at"], errors="coerce")
        hist_all["status_ends_at"] = pd.to_datetime(hist_all["status_ends_at"], errors="coerce")

        # Filter by date range — include events that started OR ended in range
        hist_filtered = hist_all[
            (hist_all["status_starts_at"] >= restr_cutoff)
            | (hist_all["status_ends_at"] >= restr_cutoff)
            | (hist_all["current_status_flag"] == 1)
        ]

        if len(hist_filtered) > 0:
            # Count by team
            hist_by_team = (
                hist_filtered.groupby("team")
                .agg(
                    events=("employee_id", "count"),
                    unique_tutors=("employee_id", "nunique"),
                    avg_days=("days_in_effect", "mean"),
                )
                .reset_index()
                .rename(columns={"team": "Team"})
                .sort_values("Team")
            )
            hist_by_team["avg_days"] = hist_by_team["avg_days"].round(0).astype(int)

            st.dataframe(
                hist_by_team.rename(columns={
                    "events": "Restriction Events", "unique_tutors": "Unique Tutors",
                    "avg_days": "Avg Days Per Event",
                }),
                hide_index=True, use_container_width=True,
            )

            st.markdown("")
            hist_display = (
                hist_filtered[["employee_name", "team", "tier", "update_type",
                                "status_starts_at", "status_ends_at", "days_in_effect",
                                "current_status_flag"]]
                .rename(columns={
                    "employee_name": "Tutor", "team": "Team", "tier": "Tier",
                    "update_type": "Set By", "status_starts_at": "Start",
                    "status_ends_at": "End", "days_in_effect": "Days",
                    "current_status_flag": "Current",
                })
                .sort_values(["Tutor", "Start"], ascending=[True, False])
            )
            hist_display["Start"] = hist_display["Start"].dt.strftime("%Y-%m-%d")
            hist_display["End"] = hist_display["End"].dt.strftime("%Y-%m-%d").fillna("Present")
            hist_display["Days"] = hist_display["Days"].fillna(0).astype(int)
            hist_display["Current"] = hist_display["Current"].map({1: "Yes", 0: "No"})

            # Add flag
            hist_display.insert(0, "Flag", hist_display["Tutor"].apply(get_restr_flag))

            st.markdown(
                "<p style='font-size:0.78rem; color:#64748b; margin-bottom:8px;'>"
                "🔴 3+ restrictions in past year &nbsp;&nbsp;|&nbsp;&nbsp; "
                "🟡 2+ restrictions in past 6 months</p>",
                unsafe_allow_html=True,
            )

            hf1, hf2, hf3 = st.columns([2, 2, 1])
            with hf1:
                hist_teams = sorted(hist_display["Team"].dropna().unique())
                sel_hist_team = st.multiselect("Filter by Team", hist_teams, key="hist_restr_team")
            with hf2:
                hist_tutors = sorted(hist_display["Tutor"].dropna().unique())
                sel_hist_tutor = st.multiselect("Filter by Tutor", hist_tutors, key="hist_restr_tutor")
            with hf3:
                show_flagged_hist = st.selectbox("Show", ["All", "All Flagged", "🔴 3+ / Year", "🟡 2+ / 6mo"], key="hist_flagged_only")
            if sel_hist_team:
                hist_display = hist_display[hist_display["Team"].isin(sel_hist_team)]
            if sel_hist_tutor:
                hist_display = hist_display[hist_display["Tutor"].isin(sel_hist_tutor)]
            if show_flagged_hist == "🔴 3+ / Year":
                hist_display = hist_display[hist_display["Flag"] == "🔴"]
            elif show_flagged_hist == "🟡 2+ / 6mo":
                hist_display = hist_display[hist_display["Flag"] == "🟡"]
            elif show_flagged_hist == "All Flagged":
                hist_display = hist_display[hist_display["Flag"] != ""]

            st.dataframe(hist_display, hide_index=True, use_container_width=True,
                         height=min(600, len(hist_display) * 35 + 60))
        else:
            st.info("No restriction events found in the selected date range.")

    elif page == "📅 Meetings":

        mtg_range_options = {
            "Past 2 Years": 24,
            "Past Year": 12,
            "Past 6 Months": 6,
            "Past 3 Months": 3,
            "Past Month": 1,
        }
        sel_range = st.selectbox("Date Range", list(mtg_range_options.keys()), index=0, key="mtg_range")
        sel_months = mtg_range_options[sel_range]

        df_meetings_filtered = load_meeting_data(lookback_months=sel_months)

        from dateutil.relativedelta import relativedelta
        range_start = (pd.Timestamp.now() - pd.DateOffset(months=sel_months)).strftime("%B %d, %Y")
        range_end = date.today().strftime("%B %d, %Y")

        st.markdown(
            f"<p class='section-label'>Meeting Frequency</p>"
            f"<p class='section-title'>1-on-1 & Group Meetings</p>"
            f"<p style='color:#64748b; font-size:0.82rem; margin-top:-12px;'>Showing data from {range_start} to {range_end}</p>",
            unsafe_allow_html=True,
        )

        mtg = df_meetings_filtered[df_meetings_filtered["faculty_leader"].isin(selected_managers)].copy()

        mm1, mm2, mm3, mm4 = st.columns(4)
        mm1.metric("Avg 1:1s per Tutor", f"{mtg['attended_1on1_meetings'].mean():.1f}")
        mm2.metric("Avg 1:1 Hours", f"{mtg['1on1_meeting_hours'].mean():.1f}")
        mm3.metric("Avg Group Meetings", f"{mtg['attended_group_meetings'].mean():.1f}")
        avg_days = mtg["days_since_last_1on1"].mean()
        mm4.metric("Avg Days Since Last 1:1", f"{avg_days:.0f}" if not pd.isna(avg_days) else "—")

        st.markdown("")

        # ── Meeting Alerts (always based on full 2-year data) ─────────────────
        mtg_full = load_meeting_data(lookback_months=24)
        mtg_full = mtg_full[mtg_full["faculty_leader"].isin(selected_managers)].copy()
        mtg_full["hire_date"] = pd.to_datetime(mtg_full["hire_date"], errors="coerce")
        today_ts = pd.Timestamp.now()
        mtg_full["days_employed"] = (today_ts - mtg_full["hire_date"]).dt.days

        # Also add days_employed to mtg for display
        mtg["hire_date"] = pd.to_datetime(mtg["hire_date"], errors="coerce")
        mtg["days_employed"] = (today_ts - mtg["hire_date"]).dt.days

        # New tutors (< 100 days) without 1-on-1 in 3 weeks (21 days)
        new_tutors = mtg_full[mtg_full["days_employed"] < 100].copy()
        new_overdue = new_tutors[
            (new_tutors["days_since_last_1on1"] > 21) | (new_tutors["days_since_last_1on1"].isna())
        ].sort_values("tutor")

        # Veteran tutors (>= 100 days) without 1-on-1 in 8 weeks (56 days)
        vet_tutors = mtg_full[mtg_full["days_employed"] >= 100].copy()
        vet_overdue = vet_tutors[
            (vet_tutors["days_since_last_1on1"] > 56) | (vet_tutors["days_since_last_1on1"].isna())
        ].sort_values("tutor")

        new_html = ""
        if len(new_overdue) > 0:
            items = ""
            for _, row in new_overdue.iterrows():
                days_since = f"{int(row['days_since_last_1on1'])} days" if pd.notna(row["days_since_last_1on1"]) else "no meeting on record"
                next_mtg_str = row["next_1on1"].strftime("%Y-%m-%d") if pd.notna(row.get("next_1on1")) else "none scheduled"
                items += (
                    f"<div style='background:white; border:1px solid #fecaca; border-radius:6px; padding:8px 12px; margin:6px 0;'>"
                    f"<p style='color:#1e293b; font-weight:600; font-size:0.85rem; margin:0;'>{row['tutor']}</p>"
                    f"<table style='width:100%; font-size:0.78rem; color:#64748b; margin-top:4px;'>"
                    f"<tr><td style='padding:1px 0;'>Faculty Leader</td><td style='padding:1px 0; text-align:right; color:#1e293b;'>{row['faculty_leader']}</td></tr>"
                    f"<tr><td style='padding:1px 0;'>Last 1:1</td><td style='padding:1px 0; text-align:right; color:#991b1b; font-weight:600;'>{days_since} ago</td></tr>"
                    f"<tr><td style='padding:1px 0;'>Next 1:1</td><td style='padding:1px 0; text-align:right; color:#1e293b;'>{next_mtg_str}</td></tr>"
                    f"<tr><td style='padding:1px 0;'>Hire Date</td><td style='padding:1px 0; text-align:right; color:#1e293b;'>{row['hire_date'].strftime('%b %d, %Y')} ({int(row['days_employed'])}d)</td></tr>"
                    f"</table></div>"
                )
            new_html = (
                "<div style='background:#fef2f2; border:1px solid #fecaca; border-radius:10px; padding:14px 16px; height:100%;'>"
                "<p style='color:#991b1b; font-weight:600; font-size:0.8rem; margin:0 0 10px 0;'>"
                "🔴 NEW TUTORS — No 1:1 in 3+ weeks</p>"
                f"{items}</div>"
            )

        vet_html = ""
        if len(vet_overdue) > 0:
            items = ""
            for _, row in vet_overdue.iterrows():
                days_since = f"{int(row['days_since_last_1on1'])} days" if pd.notna(row["days_since_last_1on1"]) else "no meeting on record"
                next_mtg_str = row["next_1on1"].strftime("%Y-%m-%d") if pd.notna(row.get("next_1on1")) else "none scheduled"
                items += (
                    f"<div style='background:white; border:1px solid #fde68a; border-radius:6px; padding:8px 12px; margin:6px 0;'>"
                    f"<p style='color:#1e293b; font-weight:600; font-size:0.85rem; margin:0;'>{row['tutor']}</p>"
                    f"<table style='width:100%; font-size:0.78rem; color:#64748b; margin-top:4px;'>"
                    f"<tr><td style='padding:1px 0;'>Faculty Leader</td><td style='padding:1px 0; text-align:right; color:#1e293b;'>{row['faculty_leader']}</td></tr>"
                    f"<tr><td style='padding:1px 0;'>Last 1:1</td><td style='padding:1px 0; text-align:right; color:#92400e; font-weight:600;'>{days_since} ago</td></tr>"
                    f"<tr><td style='padding:1px 0;'>Next 1:1</td><td style='padding:1px 0; text-align:right; color:#1e293b;'>{next_mtg_str}</td></tr>"
                    f"</table></div>"
                )
            vet_html = (
                "<div style='background:#fffbeb; border:1px solid #fde68a; border-radius:10px; padding:14px 16px; height:100%;'>"
                "<p style='color:#92400e; font-weight:600; font-size:0.8rem; margin:0 0 10px 0;'>"
                "🟡 VETERAN TUTORS — No 1:1 in 8+ weeks</p>"
                f"{items}</div>"
            )

        # Build sets of flagged tutors for table highlighting
        new_overdue_names = set(new_overdue["tutor"].tolist()) if len(new_overdue) > 0 else set()
        vet_overdue_names = set(vet_overdue["tutor"].tolist()) if len(vet_overdue) > 0 else set()

        if len(new_overdue) > 0 or len(vet_overdue) > 0:
            ac1, ac2 = st.columns(2)
            with ac1:
                with st.expander(f"🔴 New Tutors — No 1:1 in 3+ weeks ({len(new_overdue)})", expanded=False):
                    if len(new_overdue) > 0:
                        st.markdown(new_html, unsafe_allow_html=True)
                    else:
                        st.success("All new tutors are up to date.")
            with ac2:
                with st.expander(f"🟡 Veteran Tutors — No 1:1 in 8+ weeks ({len(vet_overdue)})", expanded=False):
                    if len(vet_overdue) > 0:
                        st.markdown(vet_html, unsafe_allow_html=True)
                    else:
                        st.success("All veteran tutors are up to date.")
            st.markdown("")

        fl_mtg_summary = (
            mtg.groupby("faculty_leader")
            .agg(
                tutors=("tutor", "count"),
                avg_1on1s=("attended_1on1_meetings", "mean"),
                total_1on1_hrs=("1on1_meeting_hours", "sum"),
                avg_group=("attended_group_meetings", "mean"),
                avg_days_since=("days_since_last_1on1", "mean"),
            )
            .reset_index()
            .rename(columns={"faculty_leader": "Faculty Leader"})
            .sort_values("avg_1on1s", ascending=False)
        )
        for c in ["avg_1on1s", "total_1on1_hrs", "avg_group", "avg_days_since"]:
            fl_mtg_summary[c] = fl_mtg_summary[c].round(1)

        col_mtg_chart, col_mtg_table = st.columns([1.3, 1])

        with col_mtg_chart:
            fig_mtg = go.Figure()
            fig_mtg.add_trace(go.Bar(
                x=fl_mtg_summary["Faculty Leader"], y=fl_mtg_summary["avg_1on1s"],
                name="Avg 1:1 Meetings", marker_color="#3b82f6",
                text=fl_mtg_summary["avg_1on1s"], textposition="outside", textfont=dict(size=12),
            ))
            fig_mtg.add_trace(go.Bar(
                x=fl_mtg_summary["Faculty Leader"], y=fl_mtg_summary["avg_group"],
                name="Avg Group Meetings", marker_color="#8b5cf6",
                text=fl_mtg_summary["avg_group"], textposition="outside", textfont=dict(size=12),
            ))
            fig_mtg.update_layout(
                barmode="group", plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
                font=dict(family="DM Sans", color="#475569"),
                legend=dict(orientation="h", y=1.08, x=0.5, xanchor="center", font=dict(size=12)),
                margin=dict(l=40, r=20, t=40, b=60),
                xaxis=dict(tickangle=-30, gridcolor="rgba(226,232,240,0.8)"),
                yaxis=dict(gridcolor="rgba(226,232,240,0.8)", title="Avg Meetings per Tutor"),
                height=400,
            )
            st.plotly_chart(fig_mtg, use_container_width=True)

        with col_mtg_table:
            st.dataframe(
                fl_mtg_summary.rename(columns={
                    "tutors": "Tutors", "avg_1on1s": "Avg 1:1s",
                    "total_1on1_hrs": "Total 1:1 Hrs", "avg_group": "Avg Group",
                    "avg_days_since": "Avg Days Since Last 1:1",
                }),
                hide_index=True, use_container_width=True, height=400,
            )

        st.markdown("")
        st.markdown(
            "<p class='section-label'>Attention</p>"
            "<p class='section-title'>Tutors by Days Since Last 1-on-1</p>",
            unsafe_allow_html=True,
        )

        fig_days = go.Figure()
        for mgr in sorted(mtg["faculty_leader"].unique()):
            mgr_data = mtg[mtg["faculty_leader"] == mgr]
            fig_days.add_trace(go.Box(
                y=mgr_data["days_since_last_1on1"], name=mgr, boxmean=True,
                marker_color="#3b82f6", line_color="#2563eb",
                fillcolor="rgba(59,130,246,0.12)",
                text=mgr_data["tutor"],
                hovertemplate="<b>%{text}</b><br>Days since last 1:1: %{y}<extra></extra>",
            ))
        fig_days.update_layout(
            plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
            font=dict(family="DM Sans", color="#475569"),
            margin=dict(l=40, r=20, t=20, b=60),
            yaxis=dict(gridcolor="rgba(226,232,240,0.8)", title="Days Since Last 1:1"),
            xaxis=dict(tickangle=-30), showlegend=False, height=350,
        )
        st.plotly_chart(fig_days, use_container_width=True)

        st.markdown("")
        st.markdown(
            "<p class='section-label'>Detail</p>"
            "<p class='section-title'>Tutor-Level Meeting Log</p>",
            unsafe_allow_html=True,
        )

        mtg_fl_options = sorted(mtg["faculty_leader"].dropna().unique())
        mtg_tutor_options = sorted(mtg["tutor"].dropna().unique())
        mf1, mf2, mf3 = st.columns([2, 2, 1])
        with mf1:
            sel_mtg_fl = st.multiselect("Filter by Faculty Leader", mtg_fl_options, key="mtg_fl_filter")
        with mf2:
            sel_mtg_tutor = st.multiselect("Filter by Tutor", mtg_tutor_options, key="mtg_tutor_filter")
        with mf3:
            show_flagged_mtg = st.selectbox("Show", ["All", "All Flagged", "🔴 New Tutors", "🟡 Veterans"], key="mtg_flagged_only")

        mtg_display = (
            mtg[["faculty_leader", "tutor", "tutor_type", "attended_1on1_meetings",
                 "1on1_meeting_hours", "last_attended_1on1", "days_since_last_1on1",
                 "attended_group_meetings", "next_1on1"]]
            .rename(columns={
                "faculty_leader": "Faculty Leader", "tutor": "Tutor", "tutor_type": "Type",
                "attended_1on1_meetings": "1:1 Count", "1on1_meeting_hours": "1:1 Hours",
                "last_attended_1on1": "Last 1:1", "days_since_last_1on1": "Days Since",
                "attended_group_meetings": "Group Mtgs", "next_1on1": "Next 1:1",
            })
            .sort_values(["Faculty Leader", "Days Since"], ascending=[True, False])
        )
        mtg_display["Last 1:1"] = mtg_display["Last 1:1"].dt.strftime("%Y-%m-%d")
        mtg_display["Next 1:1"] = pd.to_datetime(mtg_display["Next 1:1"], errors="coerce").dt.strftime("%Y-%m-%d").fillna("—")
        if sel_mtg_fl:
            mtg_display = mtg_display[mtg_display["Faculty Leader"].isin(sel_mtg_fl)]
        if sel_mtg_tutor:
            mtg_display = mtg_display[mtg_display["Tutor"].isin(sel_mtg_tutor)]


        # Add flag column
        def get_flag(tutor_name):
            if tutor_name in new_overdue_names:
                return "🔴"
            elif tutor_name in vet_overdue_names:
                return "🟡"
            return ""
        mtg_display.insert(0, "Flag", mtg_display["Tutor"].apply(get_flag))
        if show_flagged_mtg == "🔴 New Tutors":
            mtg_display = mtg_display[mtg_display["Flag"] == "🔴"]
        elif show_flagged_mtg == "🟡 Veterans":
            mtg_display = mtg_display[mtg_display["Flag"] == "🟡"]
        elif show_flagged_mtg == "All Flagged":
            mtg_display = mtg_display[mtg_display["Flag"] != ""]



        st.markdown(
            "<p style='font-size:0.78rem; color:#64748b; margin-bottom:8px;'>"
            "🔴 New tutor (&lt;100 days) — no 1:1 in 3+ weeks &nbsp;&nbsp;|&nbsp;&nbsp; "
            "🟡 Veteran tutor — no 1:1 in 8+ weeks</p>",
            unsafe_allow_html=True,
        )
        st.dataframe(mtg_display, hide_index=True, use_container_width=True,
                     height=min(600, len(mtg_display) * 35 + 60))



    # ══════════════════════════════════════════════════════════════════════════
    # PAGE — PREP TIME
    # ══════════════════════════════════════════════════════════════════════════
    elif page == "⏱️ Prep Time":
        st.markdown(
            "<p class='section-label'>Session & Prep Hours</p>"
            "<p class='section-title'>Attended, Unattended & Prep Time</p>",
            unsafe_allow_html=True,
        )
        st.markdown(
            "<p style='color:#64748b; font-size:0.8rem; font-style:italic; margin-top:-8px;'>"
            "ℹ️ Prep Time only includes <b>Session Preparation</b> and <b>Email or Slack Communication</b> "
            "logged events — it does not include professional development, meetings, or other event categories.</p>",
            unsafe_allow_html=True,
        )

        prep_range = {"Past 4 Weeks": 4, "Past 8 Weeks": 8, "Past 12 Weeks": 12}
        sel_prep_range = st.selectbox("Date Range", list(prep_range.keys()), index=2, key="prep_range")
        sel_prep_weeks = prep_range[sel_prep_range]
        prep_data = load_prep_time(lookback_weeks=sel_prep_weeks)
        prep = prep_data[prep_data["fl"].isin(selected_managers)].copy()

        from datetime import timedelta
        _today = date.today()
        _current_week_sunday = _today - timedelta(days=(_today.weekday() + 1) % 7)
        range_end = _current_week_sunday - timedelta(days=1)
        range_start = range_end - timedelta(weeks=sel_prep_weeks) + timedelta(days=1)
        st.markdown(
            f"<p style='color:#64748b; font-size:0.82rem; margin-top:-12px;'>"
            f"Showing data from {range_start.strftime('%B %d, %Y')} to {range_end.strftime('%B %d, %Y')}</p>",
            unsafe_allow_html=True,
        )

        tutor_summary = (
            prep.groupby(["tutor_name", "fl", "tier", "delivery_target"])
            .agg(attended=("attended_sessions", "sum"), prep=("session_and_email_prep", "sum"),
                 unattended=("unattended_sessions", "sum"))
            .reset_index().sort_values("tutor_name")
        )
        for c in ["attended", "prep", "unattended"]:
            tutor_summary[c] = tutor_summary[c].round(1)
        tutor_summary["total"] = (tutor_summary["attended"] + tutor_summary["prep"] + tutor_summary["unattended"]).round(1)
        tutor_summary["pct_attended"] = (tutor_summary["attended"] / tutor_summary["total"].replace(0, np.nan) * 100).round(1)
        tutor_summary["pct_prep"] = (tutor_summary["prep"] / tutor_summary["total"].replace(0, np.nan) * 100).round(1)
        tutor_summary["pct_unattended"] = (tutor_summary["unattended"] / tutor_summary["total"].replace(0, np.nan) * 100).round(1)

        pm1, pm2, pm3, pm4 = st.columns(4)
        pm1.metric("Avg % Attended", f"{tutor_summary['pct_attended'].mean():.1f}%")
        pm2.metric("Avg % Prep Time", f"{tutor_summary['pct_prep'].mean():.1f}%")
        pm3.metric("Avg % Unattended", f"{tutor_summary['pct_unattended'].mean():.1f}%")
        pm4.metric("Total Tutors", len(tutor_summary))

        # Determine flagged tutors — same logic as the row-highlight rule,
        # captured via % Unattended threshold once Prep > 0 (or Prep % alone at same thresholds)
        def flag_severity(row):
            prep_pct = row.get("pct_prep", 0)
            unatt_pct = row.get("pct_unattended", 0)
            prep_hrs = row.get("prep", 0)
            if pd.isna(prep_pct) or pd.isna(unatt_pct):
                return None

            # Effective % used for flagging — prep alone, or combined if prep > 0
            eff_pct = prep_pct
            if prep_hrs and prep_hrs > 0:
                eff_pct = max(eff_pct, prep_pct + unatt_pct)

            if eff_pct >= 20:
                return "red"
            elif eff_pct >= 15:
                return "orange"
            elif eff_pct >= 10:
                return "yellow"
            return None

        tutor_summary["_severity"] = tutor_summary.apply(flag_severity, axis=1)
        tutor_summary["_flagged"] = tutor_summary["_severity"].notna()

        st.markdown("")
        st.markdown(
            "<p class='section-label'>Flags</p>"
            "<p class='section-title'>Tutors Flagged (Prep / Unattended Time)</p>",
            unsafe_allow_html=True,
        )

        total_tutors_all = len(tutor_summary)
        total_flagged_all = int(tutor_summary["_flagged"].sum())
        pct_flagged_all = round(total_flagged_all / total_tutors_all * 100, 1) if total_tutors_all > 0 else 0
        red_count_all = int((tutor_summary["_severity"] == "red").sum())
        orange_count_all = int((tutor_summary["_severity"] == "orange").sum())
        yellow_count_all = int((tutor_summary["_severity"] == "yellow").sum())

        fg1, fg2, fg3, fg4, fg5 = st.columns(5)
        fg1.metric("Total Tutors Flagged", f"{total_flagged_all} of {total_tutors_all}")
        fg2.metric("% Flagged", f"{pct_flagged_all:.1f}%")
        fg3.metric("🔴 Red (≥20%)", red_count_all)
        fg4.metric("🟠 Orange (≥15%)", orange_count_all)
        fg5.metric("🟡 Yellow (≥10%)", yellow_count_all)

        st.markdown("")
        tutor_summary["_is_red"] = tutor_summary["_severity"] == "red"
        tutor_summary["_is_orange"] = tutor_summary["_severity"] == "orange"
        tutor_summary["_is_yellow"] = tutor_summary["_severity"] == "yellow"

        fl_flag_summary = (
            tutor_summary.groupby("fl")
            .agg(
                total_tutors=("tutor_name", "count"),
                flagged=("_flagged", "sum"),
                red=("_is_red", "sum"),
                orange=("_is_orange", "sum"),
                yellow=("_is_yellow", "sum"),
            )
            .reset_index()
            .rename(columns={
                "fl": "Faculty Leader", "total_tutors": "Total Tutors", "flagged": "Flagged",
                "red": "🔴 Red", "orange": "🟠 Orange", "yellow": "🟡 Yellow",
            })
            .sort_values("Faculty Leader")
        )
        for c in ["Flagged", "🔴 Red", "🟠 Orange", "🟡 Yellow"]:
            fl_flag_summary[c] = fl_flag_summary[c].astype(int)
        fl_flag_summary["% Flagged"] = (fl_flag_summary["Flagged"] / fl_flag_summary["Total Tutors"] * 100).round(1)

        fl_flag_summary = fl_flag_summary[
            ["Faculty Leader", "Total Tutors", "Flagged", "% Flagged", "🔴 Red", "🟠 Orange", "🟡 Yellow"]
        ]

        def highlight_fl_flag_pct(row):
            styles = [""] * len(row)
            pct = row.get("% Flagged", 0)
            if pd.notna(pct):
                if pct >= 20:
                    color = "background-color: rgba(239,68,68,0.15)"
                elif pct >= 15:
                    color = "background-color: rgba(249,115,22,0.15)"
                elif pct >= 10:
                    color = "background-color: rgba(234,179,8,0.15)"
                else:
                    color = ""
                if color:
                    idx = list(row.index).index("% Flagged")
                    styles[idx] = color
            return styles

        styled_fl_flags = fl_flag_summary.style.apply(highlight_fl_flag_pct, axis=1).format({"% Flagged": "{:.1f}%"})
        st.dataframe(styled_fl_flags, hide_index=True, use_container_width=True,
                     height=min(500, len(fl_flag_summary) * 35 + 60))

        st.markdown("")
        st.markdown(
            "<p class='section-label'>By Faculty Leader</p>"
            "<p class='section-title'>Team Averages</p>",
            unsafe_allow_html=True,
        )

        fl_summary = (
            tutor_summary.groupby("fl")
            .agg(tutors=("tutor_name", "count"), avg_pct_attended=("pct_attended", "mean"),
                 avg_pct_prep=("pct_prep", "mean"), avg_pct_unattended=("pct_unattended", "mean"))
            .reset_index().rename(columns={"fl": "Faculty Leader"}).sort_values("Faculty Leader")
        )
        for c in ["avg_pct_attended", "avg_pct_prep", "avg_pct_unattended"]:
            fl_summary[c] = fl_summary[c].round(1)

        col_pc, col_pt = st.columns([1.3, 1])
        with col_pc:
            fig_prep = go.Figure()
            fig_prep.add_trace(go.Bar(x=fl_summary["Faculty Leader"], y=fl_summary["avg_pct_prep"],
                name="% Prep Time", marker_color="#8b5cf6", text=fl_summary["avg_pct_prep"].apply(lambda x: f"{x:.1f}%"),
                textposition="inside", textfont=dict(size=12, color="white")))
            fig_prep.add_trace(go.Bar(x=fl_summary["Faculty Leader"], y=fl_summary["avg_pct_unattended"],
                name="% Unattended", marker_color="#94a3b8", text=fl_summary["avg_pct_unattended"].apply(lambda x: f"{x:.1f}%"),
                textposition="inside", textfont=dict(size=12, color="white")))
            fig_prep.update_layout(barmode="stack", plot_bgcolor="rgba(0,0,0,0)",
                paper_bgcolor="rgba(0,0,0,0)", font=dict(family="DM Sans", color="#475569"),
                legend=dict(orientation="h", y=1.08, x=0.5, xanchor="center", font=dict(size=12)),
                margin=dict(l=40, r=20, t=40, b=60),
                xaxis=dict(tickangle=-30, gridcolor="rgba(226,232,240,0.8)"),
                yaxis=dict(gridcolor="rgba(226,232,240,0.8)", title="Avg %"), height=400)
            st.plotly_chart(fig_prep, use_container_width=True)
        with col_pt:
            st.dataframe(fl_summary.rename(columns={"tutors": "Tutors", "avg_pct_attended": "Avg % Attended",
                "avg_pct_prep": "Avg % Prep", "avg_pct_unattended": "Avg % Unattended"}),
                hide_index=True, use_container_width=True, height=400,
                column_config={
                    "Avg % Attended": st.column_config.NumberColumn(format="%.1f%%"),
                    "Avg % Prep": st.column_config.NumberColumn(format="%.1f%%"),
                    "Avg % Unattended": st.column_config.NumberColumn(format="%.1f%%"),
                })

        st.markdown("")
        st.markdown(
            "<p class='section-label'>Trend</p>"
            "<p class='section-title'>Weekly Hours Over Time</p>",
            unsafe_allow_html=True,
        )
        weekly = prep.groupby("week_of").agg(attended=("attended_sessions", "sum"),
            prep_hrs=("session_and_email_prep", "sum"), unattended=("unattended_sessions", "sum")
        ).reset_index().sort_values("week_of")
        fig_trend = go.Figure()
        fig_trend.add_trace(go.Scatter(x=weekly["week_of"], y=weekly["prep_hrs"],
            name="Prep Time", mode="lines+markers", marker_color="#8b5cf6"))
        fig_trend.add_trace(go.Scatter(x=weekly["week_of"], y=weekly["unattended"],
            name="Unattended", mode="lines+markers", marker_color="#94a3b8"))
        fig_trend.update_layout(plot_bgcolor="rgba(0,0,0,0)", paper_bgcolor="rgba(0,0,0,0)",
            font=dict(family="DM Sans", color="#475569"),
            legend=dict(orientation="h", y=1.08, x=0.5, xanchor="center", font=dict(size=12)),
            margin=dict(l=40, r=20, t=40, b=40),
            xaxis=dict(gridcolor="rgba(226,232,240,0.8)", title="Week Of"),
            yaxis=dict(gridcolor="rgba(226,232,240,0.8)", title="Total Hours"), height=350)
        st.plotly_chart(fig_trend, use_container_width=True)

        st.markdown("")
        st.markdown(
            "<p class='section-label'>Detail</p>"
            "<p class='section-title'>Tutor-Level Breakdown</p>",
            unsafe_allow_html=True,
        )
        pf1, pf2 = st.columns(2)
        with pf1:
            sel_prep_fl = st.multiselect("Filter by Faculty Leader", sorted(tutor_summary["fl"].dropna().unique()), key="prep_fl_filter")
        with pf2:
            sel_prep_tutor = st.multiselect("Filter by Tutor", sorted(tutor_summary["tutor_name"].dropna().unique()), key="prep_tutor_filter")
        prep_display = tutor_summary.rename(columns={"tutor_name": "Tutor", "fl": "Faculty Leader",
            "tier": "Tier", "delivery_target": "Del. Target", "attended": "Attended Hrs",
            "prep": "Prep Hrs", "unattended": "Unattended Hrs", "total": "Total Hrs",
            "pct_attended": "% Attended", "pct_prep": "% Prep", "pct_unattended": "% Unattended"})
        if sel_prep_fl:
            prep_display = prep_display[prep_display["Faculty Leader"].isin(sel_prep_fl)]
        if sel_prep_tutor:
            prep_display = prep_display[prep_display["Tutor"].isin(sel_prep_tutor)]

        def highlight_prep_pct(row):
            styles = [""] * len(row)
            pct = row.get("% Prep", 0)
            if pd.notna(pct):
                if pct >= 20:
                    color = "background-color: rgba(239,68,68,0.15)"
                elif pct >= 15:
                    color = "background-color: rgba(249,115,22,0.15)"
                elif pct >= 10:
                    color = "background-color: rgba(234,179,8,0.15)"
                else:
                    color = ""
                if color:
                    idx = list(row.index).index("% Prep")
                    styles[idx] = color

            # Unattended flag — only if prep time > 0, based on combined prep + unattended %
            prep_hrs = row.get("Prep Hrs", 0)
            pct_prep_val = row.get("% Prep", 0)
            pct_unattended = row.get("% Unattended", 0)
            if pd.notna(prep_hrs) and prep_hrs > 0 and pd.notna(pct_unattended) and pd.notna(pct_prep_val):
                combined_pct = pct_prep_val + pct_unattended
                if combined_pct >= 20:
                    u_color = "background-color: rgba(239,68,68,0.15)"
                elif combined_pct >= 15:
                    u_color = "background-color: rgba(249,115,22,0.15)"
                elif combined_pct >= 10:
                    u_color = "background-color: rgba(234,179,8,0.15)"
                else:
                    u_color = ""
                if u_color:
                    idx_u = list(row.index).index("% Unattended")
                    styles[idx_u] = u_color

            return styles

        styled_prep = prep_display.style.apply(highlight_prep_pct, axis=1).format({
            "% Attended": "{:.1f}%", "% Prep": "{:.1f}%", "% Unattended": "{:.1f}%",
        })
        st.markdown(
            "<p style='font-size:0.78rem; color:#64748b; margin-bottom:8px;'>"
            "🟡 % Prep ≥10% &nbsp;&nbsp;|&nbsp;&nbsp; 🟠 ≥15% &nbsp;&nbsp;|&nbsp;&nbsp; 🔴 ≥20%"
            "&nbsp;&nbsp;&nbsp;&nbsp;·&nbsp;&nbsp;&nbsp;&nbsp;"
            "% Unattended flagged only if Prep Time > 0, using combined Prep+Unattended %: "
            "🟡 ≥10% &nbsp;&nbsp;|&nbsp;&nbsp; 🟠 ≥15% &nbsp;&nbsp;|&nbsp;&nbsp; 🔴 ≥20%</p>",
            unsafe_allow_html=True,
        )
        st.dataframe(styled_prep, hide_index=True, use_container_width=True,
                     height=min(600, len(prep_display) * 35 + 60))
        st.download_button("📥 Download Prep Time CSV",
            data=prep_display.to_csv(index=False).encode("utf-8"),
            file_name=f"prep_time_{date.today().isoformat()}.csv", mime="text/csv", key="prep_download")

    # ══════════════════════════════════════════════════════════════════════════
    # PAGE — KPI COMPARISON
    # ══════════════════════════════════════════════════════════════════════════
    elif page == "📈 KPI Comparison":
        st.markdown(
            "<p class='section-label'>Performance</p>"
            "<p class='section-title'>Team KPI Comparison</p>",
            unsafe_allow_html=True,
        )

        if not df_kpi.empty:
            kpi_date_range = df_kpi.attrs.get("kpi_date_range", "")
            st.markdown(
                f"<div style='background:#f0f9ff; border:1px solid #bae6fd; border-radius:8px; padding:10px 16px; margin-bottom:16px;'>"
                f"<p style='color:#0369a1; font-size:0.82rem; margin:0;'>"
                f"📊 <b>Date Range:</b> {kpi_date_range}</p></div>",
                unsafe_allow_html=True,
            )

        if df_kpi.empty:
            st.warning("Dashboard_Metrics.xlsx not found or empty.")
        else:
            import plotly.express as px

            # Filter out excluded teams
            kpi = df_kpi[~df_kpi["Faculty Leader Name"].isin(excluded_managers)].copy()

            metrics = [
                "% to Delivery Target",
                "% to Availability Target",
                "Prep Time %",
                "% Parents Updates Done on Time",
                "% Sessions on Time",
                "% of Active Students with Progress Updates Completed",
            ]

            # Team-level averages
            leader_group = kpi.groupby("Faculty Leader Name")[metrics].mean().reset_index()

            # Summary KPIs across all teams
            st.markdown(
                "<p class='section-label'>Overall Averages</p>",
                unsafe_allow_html=True,
            )
            k1, k2, k3 = st.columns(3)
            k1.metric("Avg Delivery %", f"{kpi['% to Delivery Target'].mean()*100:.1f}%")
            k2.metric("Avg Availability %", f"{kpi['% to Availability Target'].mean()*100:.1f}%")
            k3.metric("Avg On-Time %", f"{kpi['% Sessions on Time'].mean()*100:.1f}%")
            k4, k5, k6 = st.columns(3)
            k4.metric("Avg Parent Updates %", f"{kpi['% Parents Updates Done on Time'].mean()*100:.1f}%")
            k5.metric("Avg Prep Time %", f"{kpi['Prep Time %'].mean()*100:.1f}%")
            k6.metric("Avg Progress Updates %", f"{kpi['% of Active Students with Progress Updates Completed'].mean()*100:.1f}%")

            st.markdown("")
            st.markdown("")

            # Bar chart per metric — all teams compared
            for metric in metrics:
                plot_df = leader_group[["Faculty Leader Name", metric]].copy()
                plot_df[metric + "_pct"] = plot_df[metric] * 100
                plot_df = plot_df.sort_values(metric + "_pct", ascending=False)

                fig = go.Figure()
                fig.add_trace(go.Bar(
                    x=plot_df["Faculty Leader Name"],
                    y=plot_df[metric + "_pct"],
                    marker_color="#3b82f6",
                    text=plot_df[metric + "_pct"].apply(lambda x: f"{x:.1f}%"),
                    textposition="outside",
                    textfont=dict(size=12),
                ))

                y_max = 130 if metric == "% to Availability Target" else 110
                fig.update_layout(
                    title=dict(text=metric, font=dict(size=14, color="#1e293b"),
                               x=0.5, xanchor="center"),
                    plot_bgcolor="rgba(0,0,0,0)",
                    paper_bgcolor="rgba(0,0,0,0)",
                    font=dict(family="DM Sans", color="#475569"),
                    margin=dict(l=40, r=20, t=50, b=60),
                    xaxis=dict(tickangle=-30, gridcolor="rgba(226,232,240,0.8)"),
                    yaxis=dict(gridcolor="rgba(226,232,240,0.8)",
                               range=[0, y_max], ticksuffix="%"),
                    height=400,
                    showlegend=False,
                )

                col1, col2, col3 = st.columns([0.5, 4, 0.5])
                with col2:
                    st.plotly_chart(fig, use_container_width=True)

                st.markdown("")

            # Full KPI table
            st.markdown(
                "<p class='section-label'>Detail</p>"
                "<p class='section-title'>Team KPI Averages</p>",
                unsafe_allow_html=True,
            )

            kpi_table = leader_group.copy()
            kpi_table.columns = ["Faculty Leader"] + metrics
            for m in metrics:
                kpi_table[m] = (kpi_table[m] * 100).round(1)
            kpi_table = kpi_table.sort_values("Faculty Leader")

            st.dataframe(kpi_table, hide_index=True, use_container_width=True)


    # ══════════════════════════════════════════════════════════════════════════
    # PAGE — SCORE GUARANTEE
    # ══════════════════════════════════════════════════════════════════════════
    elif page == "📋 Full Roster":
        st.markdown(
            "<p class='section-label'>Roster</p>"
            "<p class='section-title'>Full Tutor Roster</p>",
            unsafe_allow_html=True,
        )

        roster = (
            filt[["tutor", "tutor_email", "manager", "tier", "tutor_type", "brand_composition",
                  "delivery_target", "hire_date", "tenure_years"]]
            .rename(columns={
                "tutor": "Tutor", "tutor_email": "Email", "manager": "Faculty Leader",
                "tier": "Tier", "tutor_type": "Type", "brand_composition": "Brand",
                "delivery_target": "Del. Target", "hire_date": "Hire Date",
                "tenure_years": "Tenure (yr)",
            })
            .sort_values(["Faculty Leader", "Tutor"])
        )
        roster["Hire Date"] = roster["Hire Date"].dt.strftime("%Y-%m-%d")

        # Filters
        rf1, rf2, rf3 = st.columns(3)
        with rf1:
            r_tutors = sorted(roster["Tutor"].dropna().unique())
            sel_r_tutor = st.multiselect("Filter by Tutor", r_tutors, key="roster_tutor")
        with rf2:
            r_fls = sorted(roster["Faculty Leader"].dropna().unique())
            sel_r_fl = st.multiselect("Filter by Faculty Leader", r_fls, key="roster_fl")
        with rf3:
            r_tiers = sorted(roster["Tier"].dropna().unique())
            sel_r_tier = st.multiselect("Filter by Tier", r_tiers, key="roster_tier")

        rf4, rf5, rf6 = st.columns(3)
        with rf4:
            r_types = sorted(roster["Type"].dropna().unique())
            sel_r_type = st.multiselect("Filter by Type", r_types, key="roster_type")
        with rf5:
            r_targets = sorted(roster["Del. Target"].dropna().unique())
            sel_r_target = st.multiselect("Filter by Del. Target", r_targets, key="roster_target")
        with rf6:
            r_brands = sorted(roster["Brand"].dropna().unique())
            sel_r_brand = st.multiselect("Filter by Brand", r_brands, key="roster_brand")

        if sel_r_tutor:
            roster = roster[roster["Tutor"].isin(sel_r_tutor)]
        if sel_r_fl:
            roster = roster[roster["Faculty Leader"].isin(sel_r_fl)]
        if sel_r_tier:
            roster = roster[roster["Tier"].isin(sel_r_tier)]
        if sel_r_type:
            roster = roster[roster["Type"].isin(sel_r_type)]
        if sel_r_target:
            roster = roster[roster["Del. Target"].isin(sel_r_target)]
        if sel_r_brand:
            roster = roster[roster["Brand"].isin(sel_r_brand)]

        st.dataframe(roster, hide_index=True, use_container_width=True,
                     height=min(700, len(roster) * 35 + 60))

        # Email list for Outlook
        emails = roster["Email"].dropna().unique().tolist()
        if emails:
            email_str = "; ".join(sorted(emails))
            st.markdown("")
            st.markdown(
                f"<p class='section-label'>Email List ({len(emails)} tutors)</p>",
                unsafe_allow_html=True,
            )
            st.code(email_str, language=None)
            st.download_button(
                "📥 Copy Email List as TXT",
                data=email_str,
                file_name=f"tutor_emails_{date.today().isoformat()}.txt",
                mime="text/plain",
                key="email_download",
            )

        st.markdown("")
        st.download_button(
            "📥 Download Roster CSV",
            data=roster.to_csv(index=False).encode("utf-8"),
            file_name=f"tutor_roster_{date.today().isoformat()}.csv",
            mime="text/csv",
            key="roster_download",
        )

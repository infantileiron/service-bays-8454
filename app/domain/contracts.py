PROFILE = {"title": "霜渡道班·除雪车检修泊位交班", "summary": "霜渡道路队 7 名调度员在除雪预警前安排停机检修。单车最早可用的泊位会把同一路线的车辆一起停下，共用液压架也不允许重叠。主管记录确认停用的泊位，重排需复核的派工。",
           "direction": "检修排位约束重排、路线可用性和设备停用", "object": "市政除雪车检修派工、维修泊位和共用举升设备",
           "outcome": "保有路线值守能力的除雪车检修派工时间表",
           "workflow": ["06:20 导入北岗班次和检修类别。", "06:30 查计划内更换矿料筛的可用工位。",
                        "06:45 两辆同路线车分散停机。", "07:15 给确认的工位时间锁定派工。",
                        "07:20 带班员标记 BAY-17 检修停用。", "07:25 重新编排早班和待改派工单。"]}
BASE = {"kind": "bay", "opens": 420, "closes": 660, "width_cm": 340, "state": "open", "revision": 1}
RECORDS = [
    {**BASE, "id": "BAY-17", "title": "North service deck", "tool": "hoist-a", "skills": ["screen", "pump"], "closes": 600},
    {**BASE, "id": "BAY-22", "title": "North reserve deck", "tool": "hoist-a", "skills": ["screen"], "opens": 440},
    {**BASE, "id": "BAY-25", "title": "East pump deck", "tool": "hoist-b", "skills": ["pump"], "opens": 432},
    {**BASE, "id": "BAY-30", "title": "Narrow check deck", "tool": "hoist-c", "skills": ["screen"], "width_cm": 275},
    {"id": "JOB-810", "kind": "job", "state": "booked", "bay": "BAY-17", "tool": "hoist-a", "route": "rural",
     "start": 425, "end": 450, "revision": 1},
]
POLICY = {"routes": ["docks", "oldtown", "rural"], "skills": ["screen", "pump"], "spacing": 10,
          "max_shift": 1440, "max_candidates": 12}
OTHER_POLICY = {**POLICY, "spacing": 15}
MAIN = {"text": "screen", "route": "docks", "width_cm": 310, "minutes": 30, "from": 420, "before": 590}
DEMOS = [(MAIN, "BAY-17"), ({**MAIN, "width_cm": 345}, None), ({**MAIN, "text": "pump", "route": "rural"}, "BAY-17"), ({**MAIN, "text": "pump"}, "BAY-25"),
         ({**MAIN, "before": 445}, None)]
COMMANDS = {"book_maintenance": "复核当前报价与重叠约束并排入实时工位。",
            "confirm_outage": "确认工位停用，移出与停用时段相交的派工。"}
PUBLISHER_COMMANDS = {"confirm_outage"}

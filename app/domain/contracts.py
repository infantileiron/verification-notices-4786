PROFILE = {"title": "序巷住合·必送通知确认复查", "summary": "序巷住宅合作社 5 名住务员依法定内部送达规程向成员交接缴费日程、议事规则和入住须知。未读会被误记为拒收，退件又会被重复寄到同渠道。住务员需按楼栋、住户和签收状态查本次应送件。",
           "direction": "住户个性化通知检索与退件后送达节奏", "object": "住宅合作社的必送政策版本、住户投递与确认记录",
           "outcome": "含下一送达窗口、渠道和版本确认凭证的住务通知交接单",
           "workflow": ["08:20 投入新租期的住务文件和南楼分发名单。", "08:35 住户查看到期前需要确认的通知。",
                        "08:55 接收网信与邮寄凭证，仅当版签收算完成。", "09:10 网信回执退件，进入备用渠道等待。",
                        "09:20 送达排程优先展示当前可送的另一件通知。", "09:30 复查逾期待办与备用渠道。"]}
BASE = {"kind": "notice", "revision": 1, "state": "published", "building": "south", "published": 10,
        "topic": "membership", "channels": ["online", "mail"], "title": "Co-op membership update"}
RECORDS = [
    {**BASE, "id": "HN-41", "due": 24, "title": "Membership meeting policy"},
    {**BASE, "id": "HN-52", "due": 29, "title": "Membership fees statement"},
    {**BASE, "id": "HN-64", "due": 30, "building": "north", "title": "Membership keys condition"},
    {**BASE, "id": "HN-75", "due": 31, "topic": "maintenance", "title": "Shared repairs timetable"},
    {"id": "HM-101", "kind": "member", "actor": "demo-viewer", "building": "south", "preferred": ["online", "mail"], "state": "active"},
    {"id": "HM-110", "kind": "member", "actor": "north-resident", "building": "north", "preferred": ["mail", "online"], "state": "active"},
    {"id": "DL-400", "kind": "delivery", "member": "HM-101", "notice": "HN-41", "notice_revision": 1,
     "channel": "online", "event_day": 20, "status": "sent", "revision": 1},
]
POLICY = {"day": 21, "topics": ["membership", "maintenance"], "retry_days": [2, 4, 8], "pressure_days": 3,
          "unseen_days": 2, "maximum": 12}
OTHER_POLICY = {**POLICY, "retry_days": [1, 3, 7]}
MAIN = {"text": "membership", "day": 22}
DEMOS = [(MAIN, "HN-41"), ({"text": "maintenance", "day": 22}, "HN-75"),
         ({"text": "membership", "day": 9}, None), ({"text": "other", "day": 22}, None)]
COMMANDS = {"log_delivery_outcome": "对同一住户、政策和修订登记送达渠道的确认或退回。",
            "send_policy_copy": "按当日方案和住户渠道登记一条当前版新投递。",
            "file_supplement_application": "柜台凭同一张补投申请登记一次补投；同申请号重试不新增投递。",
            "file_renewal_supplement": "续租缴费单补投申请（file_supplement_application 的别名）。"}
PUBLISHER_COMMANDS = set(COMMANDS)
# Counter windows may read the roster through the search permission; filing a
# supplement still requires the publisher/workflow write authority below.
VIEWER_COMMANDS: set[str] = set()

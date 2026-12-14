"""Create a Task Scheduler definition for the current Windows user."""
import getpass
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta
from tempfile import TemporaryDirectory
from xml.etree import ElementTree as ET

TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"


def task_name(label):
    if not re.fullmatch(r"[A-Za-z0-9 _-]{1,64}", label):
        raise ValueError("Use 1–64 letters, numbers, spaces, underscores, or hyphens for the task name.")
    return "Spacefinder-" + label


def task_xml(db_path, minutes, *, user, elevated=False, config=None):
    if not 1 <= minutes <= 44640:
        raise ValueError("Schedule interval must be between 1 and 44,640 minutes.")
    db_path = os.path.abspath(db_path)
    entry = [] if getattr(sys, "frozen", False) else [os.path.abspath(sys.argv[0])]
    args = entry + ["--db", db_path, "watch", "--interval", "1", "--runs", "1", "--log",
                    db_path + ".watch.jsonl"]
    if config:
        args += ["--backend", config["backend"]]
        for name, value in config["filters"].items():
            if isinstance(value, list):
                for entry in value:
                    args.append(f"--{name.replace('_', '-')}={entry}")
            elif value is not None:
                if name.startswith("modified"):
                    value = datetime.fromtimestamp(value).isoformat()
                args.append(f"--{name.replace('_', '-')}={value}")
        args.extend(["--", *config["roots"]])
    root = ET.Element("Task", xmlns=TASK_NAMESPACE, version="1.2")
    trigger = ET.SubElement(ET.SubElement(root, "Triggers"), "TimeTrigger")
    repeat = ET.SubElement(trigger, "Repetition")
    ET.SubElement(repeat, "Interval").text = f"PT{minutes}M"
    ET.SubElement(trigger, "StartBoundary").text = (datetime.now() + timedelta(minutes=1)).isoformat(timespec="seconds")
    principal = ET.SubElement(ET.SubElement(root, "Principals"), "Principal", id="SpacefinderUser")
    ET.SubElement(principal, "UserId").text = user
    ET.SubElement(principal, "LogonType").text = "InteractiveToken"
    ET.SubElement(principal, "RunLevel").text = "HighestAvailable" if elevated else "LeastPrivilege"
    settings = ET.SubElement(root, "Settings")
    for key, value in {"MultipleInstancesPolicy": "IgnoreNew", "DisallowStartIfOnBatteries": "false",
                       "StopIfGoingOnBatteries": "false", "StartWhenAvailable": "true",
                       "ExecutionTimeLimit": "PT0S"}.items():
        ET.SubElement(settings, key).text = value
    action = ET.SubElement(ET.SubElement(root, "Actions", Context="SpacefinderUser"), "Exec")
    ET.SubElement(action, "Command").text = sys.executable
    ET.SubElement(action, "Arguments").text = subprocess.list2cmdline(args)
    return root


def task_scheduler(label, db_path, *, minutes=None, elevated=False, replace=False, config=None):
    if os.name != "nt":
        raise ValueError("Task Scheduler requires Windows.")
    name = task_name(label)
    if minutes is None:
        command = ["schtasks.exe", "/Delete", "/TN", name, "/F"]
        status = subprocess.run(command, check=False).returncode
    else:
        user = getpass.getuser()
        if os.environ.get("USERDOMAIN"):
            user = os.environ["USERDOMAIN"] + "\\" + user
        definition = task_xml(db_path, minutes, user=user, elevated=elevated, config=config)
        with TemporaryDirectory() as temp:
            xml = os.path.join(temp, "schedule.xml")
            ET.ElementTree(definition).write(xml, encoding="utf-16", xml_declaration=True)
            command = ["schtasks.exe", "/Create", "/TN", name, "/XML", xml]
            if replace:
                command.append("/F")
            status = subprocess.run(command, check=False).returncode
    if status:
        raise OSError(f"Task Scheduler exited with code {status}.")

"""What the guide build is doing now. Displayed only, never used for decisions."""

building = False
current = {"stage": "", "done": 0, "total": 0}


def start():
    global building
    stage("Checking guide")
    building = True


def stop():
    global building
    building = False


def stage(name, done=0, total=0):
    global current
    current = {"stage": name, "done": done, "total": total}

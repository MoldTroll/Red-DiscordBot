namespace RedVoiceTray;

internal static class UpdateStop
{
    private const int TaskReady = 3;

    internal static bool Confirmed(string state, Func<IDisposable> claimPipe, Func<(int State, int Instances)> inspectTask)
    {
        if (state != "offline") return false;
        try
        {
            // 호스트는 워커를 정리한 뒤 단일 인스턴스 파이프를 해제한다.
            // 다른 요청이 연결 중이면 같은 이름으로 두 번째 파이프를 만들 수 없다.
            using var pipe = claimPipe();
            if (inspectTask == null) return true;
            // 부팅 작업이 대기열에 있거나 시작 중인 경우도 교체하지 않는다.
            return inspectTask() == (TaskReady, 0);
        }
        catch (Exception e) when (e is IOException or UnauthorizedAccessException
            or System.Runtime.InteropServices.COMException)
        {
            return false;
        }
    }
}

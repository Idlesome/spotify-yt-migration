export default function Banner({
  message,
  kind = 'error',
}: {
  message: string;
  kind?: 'error' | 'warning' | 'info';
}) {
  return <div className={`banner banner-${kind}`}>{message}</div>;
}
